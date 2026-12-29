"""`rvs code pr`: checkout, diff, review, merge, and the other changes to one pull request."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from code_pr_support import (
    FORK_REF,
    HEAD_OID,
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
from code_support import INTERNAL_HOST, error, git_repository, page, validate_output
from rvs.code import gitlocal, pr_git


if TYPE_CHECKING:
    from code_support import CodeEnv


ORIGIN = f"{INTERNAL_HOST}/acme/widget.git"
FORK_URL = f"{INTERNAL_HOST}/lunar/widget.git"


def _git(code_env: CodeEnv, *args: str) -> str:
    return code_env.git(*args, cwd=Path.cwd())


def _served(code_env: CodeEnv, *urls: str) -> tuple[Path, str]:
    """A bare repository with ``feature`` and ``refs/pull/7/head``, served for *urls*.

    Returns the bare repository and the head commit. Git rewrites each of *urls*
    to the bare repository, so the checkout's remotes keep their Code addresses.
    """
    bare = code_env.bare_repository("widget.git")
    source = code_env.work / "widget.git-source"
    code_env.git("checkout", "-q", "-b", "feature", cwd=source)
    (source / "widget.py").write_text("x = 1\n", encoding="utf-8")
    code_env.git("add", "widget.py", cwd=source)
    code_env.git("commit", "-q", "-m", "Add widget", cwd=source)
    code_env.git("push", "-q", str(bare), "feature", "HEAD:refs/pull/7/head", cwd=source)
    head = code_env.git("rev-parse", "HEAD", cwd=source)
    with code_env.git_config.open("a", encoding="utf-8") as config:
        config.write(f'[url "{bare.as_uri()}"]\n')
        for url in urls or (ORIGIN,):
            config.write(f"\tinsteadOf = {url}\n")
    return bare, head


def _clone(code_env: CodeEnv, bare: Path, name: str = "checkout") -> Path:
    """Clone *bare* as a checkout whose origin is the Code address, and enter it."""
    path = code_env.work / name
    code_env.git("clone", "-q", str(bare), str(path))
    code_env.git("remote", "set-url", "origin", ORIGIN, cwd=path)
    code_env.monkeypatch.chdir(path)
    return path


# ── checkout ─────────────────────────────────────────────────────────────────


def test_checkout_creates_a_tracking_branch(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "branch", "--show-current") == "feature"
    assert _git(code_env, "rev-parse", "HEAD") == head
    assert _git(code_env, "config", "branch.feature.remote") == "origin"
    assert _git(code_env, "config", "branch.feature.merge") == "refs/heads/feature"


def test_checkout_fast_forwards_an_existing_branch(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "branch", "feature", "main")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "rev-parse", "feature") == head


def test_checkout_force_resets_a_diverged_branch(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    path = _clone(code_env, bare)
    _git(code_env, "checkout", "-q", "-b", "feature")
    (path / "mine.txt").write_text("mine\n", encoding="utf-8")
    _git(code_env, "add", "mine.txt")
    _git(code_env, "commit", "-q", "-m", "Mine")
    for args in ((), ("--force",)):
        code_env.resolve("acme/widget", params={"realm": "internal"})
        add_pull(code_env, head_sha=head)
        result = code_env.invoke("pr", "checkout", "7", *args)
        if not args:
            assert result.exit_code == 128, result.output
    assert result.exit_code == 0, result.output
    assert _git(code_env, "rev-parse", "HEAD") == head


def test_checkout_detached_or_with_another_name(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    detached = code_env.invoke("pr", "checkout", "7", "--detach")
    assert detached.exit_code == 0, detached.output
    assert _git(code_env, "branch", "--show-current") == ""

    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    named = code_env.invoke("pr", "checkout", "7", "-b", "review/7", "--recurse-submodules")
    assert named.exit_code == 0, named.output
    assert _git(code_env, "branch", "--show-current") == "review/7"


def test_checkout_of_a_deleted_head_uses_the_pull_ref(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_ref_exists=False)

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "rev-parse", "HEAD") == head
    assert _git(code_env, "config", "branch.feature.merge") == "refs/pull/7/head"

    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_ref_exists=False)
    again = code_env.invoke("pr", "checkout", "7")
    assert again.exit_code == 0, again.output

    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_ref_exists=False)
    detached = code_env.invoke("pr", "checkout", "7", "--detach")
    assert detached.exit_code == 0, detached.output


def test_checkout_without_a_code_remote_fetches_from_the_clone_address(
    code_env: CodeEnv,
) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "remote", "set-url", "origin", "https://example.test/elsewhere.git")
    code_env.resolve("acme/widget")
    add_pull(code_env, head_sha=head, head_unlinked_reason="author_lost_access")

    result = code_env.invoke("pr", "checkout", "7", "-R", "acme/widget", "-b", "pr7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "config", "branch.pr7.remote") == ORIGIN


def test_checkout_of_a_fork_uses_its_remote(code_env: CodeEnv) -> None:
    bare, head = _served(code_env, ORIGIN, FORK_URL)
    _clone(code_env, bare)
    _git(code_env, "remote", "add", "lunar", FORK_URL)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_repository_ref=FORK_REF, head_repository=fork_head())

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "config", "branch.feature.remote") == "lunar"


def test_checkout_of_a_readable_fork_fetches_its_clone_address(code_env: CodeEnv) -> None:
    bare, head = _served(code_env, ORIGIN, FORK_URL)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(
        code_env,
        head_sha=head,
        head_ref="main",
        head_repository_ref=FORK_REF,
        head_repository=fork_head(),
    )
    code_env.add(
        "GET",
        f"/v0/code/repositories/{FORK_REF}",
        json=git_repository(namespace="lunar", ref=FORK_REF),
    )

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "branch", "--show-current") == "lunar/main"
    assert _git(code_env, "config", "branch.lunar/main.remote") == FORK_URL


@pytest.mark.parametrize("fork", [fork_head(readable=False), fork_head(deleted=True)])
def test_checkout_of_an_unreachable_fork_uses_the_pull_ref(
    code_env: CodeEnv, fork: dict[str, Any]
) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_repository_ref=FORK_REF, head_repository=fork)

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "config", "branch.feature.merge") == "refs/pull/7/head"


def test_checkout_when_the_fork_cannot_be_read(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, head_repository_ref=FORK_REF, head_repository=fork_head())
    code_env.add(
        "GET", f"/v0/code/repositories/{FORK_REF}", status=404, json=error("NotFound", "Gone.")
    )

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "config", "branch.feature.merge") == "refs/pull/7/head"


def test_checkout_exits_with_gits_status(code_env: CodeEnv) -> None:
    bare, _head = _served(code_env)
    _clone(code_env, bare)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_ref="gone")

    result = code_env.invoke("pr", "checkout", "7")

    assert result.exit_code == 128


def test_checkout_outside_a_checkout_is_a_usage_error(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "checkout", "7", "-R", "acme/widget")

    assert result.exit_code == 2
    assert not code_env.requests()


# ── diff ─────────────────────────────────────────────────────────────────────


def _files(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "base_sha": "b" * 40,
        "head_sha": HEAD_OID,
        "items": items,
        "merge_base_sha": "b" * 40,
        "next_cursor": None,
        "truncated": False,
    }


_PATCH = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new"


def _changed_files() -> list[dict[str, Any]]:
    return [
        {
            "additions": 1,
            "binary": False,
            "deletions": 1,
            "old_path": None,
            "patch": _PATCH,
            "path": "a.py",
            "status": "modified",
        },
        {
            "additions": 0,
            "binary": True,
            "deletions": 0,
            "old_path": None,
            "patch": None,
            "path": "logo.png",
            "status": "added",
        },
        {
            "additions": 0,
            "binary": False,
            "deletions": 0,
            "old_path": "old.txt",
            "patch": None,
            "path": "new.txt",
            "status": "renamed",
        },
        {
            "additions": 0,
            "binary": True,
            "deletions": 0,
            "old_path": None,
            "patch": None,
            "path": "gone.png",
            "status": "removed",
        },
    ]


def test_diff_from_the_api_without_local_commits(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=_files(_changed_files()))

    result = code_env.invoke("pr", "diff", "7", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        _PATCH + "\n"
        "diff --git a/logo.png b/logo.png\nBinary files /dev/null and b/logo.png differ\n"
        "diff --git a/old.txt b/new.txt\n"
        "diff --git a/gone.png b/gone.png\nBinary files a/gone.png and /dev/null differ\n"
    )


def test_diff_colors_and_names(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=_files(_changed_files()))
    colored = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", "--color", "always")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=_files(_changed_files()))
    names = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", "--name-only")

    assert "\x1b[32m+new\x1b[m" in colored.stdout and "\x1b[31m-old\x1b[m" in colored.stdout
    assert "\x1b[36m@@ -1 +1 @@\x1b[m" in colored.stdout
    assert names.stdout == "a.py\nlogo.png\nnew.txt\ngone.png\n"


def test_diff_json_lists_files(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=_files(_changed_files()))

    result = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", root_json=True)

    data = validate_output(result.stdout, "pull-request-file", array=True)
    assert data[1]["isBinary"] is True and data[1]["changeType"] == "ADDED"
    assert data[2]["previousPath"] == "old.txt"
    # gh's word for a removed file.
    assert data[3]["changeType"] == "DELETED"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["--color", "sometimes"],
            'Invalid value "sometimes" for --color: use always, never, or auto.',
        ),
        (["--name-only", "--patch"], "Pass either --name-only or --patch, not both."),
    ],
)
def test_diff_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "diff", "7", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_diff_uses_local_commits(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "fetch", "-q", "origin", "feature")
    base = _git(code_env, "rev-parse", "main")
    for args, expected in (
        ((), "+x = 1"),
        (("--name-only",), "widget.py"),
        (("--patch",), "Subject: [PATCH] Add widget"),
    ):
        code_env.resolve("acme/widget", params={"realm": "internal"})
        add_pull(code_env, head_sha=head, merge_base_sha=base)
        result = code_env.invoke("pr", "diff", "7", *args)
        assert result.exit_code == 0, result.output
        assert expected in result.stdout


def test_diff_patch_needs_local_commits(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", "--patch", root_json=False)

    assert result.exit_code == 1
    assert "rvs code pr checkout 7" in result.stderr


# ── review ───────────────────────────────────────────────────────────────────


def _review(state: str = "approved", body: str = "") -> dict[str, Any]:
    return {
        "author": code_person("carol"),
        "body": body,
        "commit_sha": HEAD_OID,
        "dismissed": False,
        "id": "rv1",
        "mentions_not_notified": [],
        "state": state,
        "submitted_at": "2026-12-06T10:00:00Z",
    }


@pytest.mark.parametrize(
    ("flag", "event", "message"),
    [
        ("--approve", "approve", "Approved pull request acme/widget#7"),
        ("--request-changes", "request_changes", "Requested changes to pull request acme/widget#7"),
        ("--comment", "comment", "Reviewed pull request acme/widget#7"),
    ],
)
def test_review_events(code_env: CodeEnv, flag: str, event: str, message: str) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/reviews",
        status=201,
        match_json={"event": event, "body": "Noted"},
        json=_review(event),
    )

    result = code_env.invoke("pr", "review", "7", "-R", "acme/widget", flag, "-b", "Noted")

    assert result.exit_code == 0, result.output
    assert message in result.stdout


def test_review_json_follows_gh_fields(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("POST", f"{PULLS}/7/reviews", status=201, json=_review(body=""))

    result = code_env.invoke("pr", "review", "7", "-R", "acme/widget", "-a", root_json=True)

    data = validate_output(result.stdout, "pull-request-review")
    assert data["state"] == "APPROVED"
    assert data["commit"] == {"oid": HEAD_OID}


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["-a", "-c"], "Pass either --approve or --comment, not both."),
        ([], "Without a terminal, pass --approve, --request-changes, or --comment."),
        (["-c"], "--comment needs a body: pass --body or --body-file."),
        (["-r", "-b", " "], "--request-changes needs a body"),
    ],
)
def test_review_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "review", "7", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert not code_env.requests()


def test_review_in_a_terminal_chooses_and_edits(code_env: CodeEnv, monkeypatch) -> None:
    import rvs.interactive

    code_env.interactive()
    monkeypatch.setattr(rvs.interactive, "select_index", lambda **kwargs: 2)
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: "From the editor")
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/reviews",
        status=201,
        match_json={"event": "comment", "body": "From the editor"},
        json=_review("commented"),
    )

    result = code_env.invoke("pr", "review", "7", "-R", "acme/widget")

    assert result.exit_code == 0, result.output


def test_review_editor_left_blank_is_refused(code_env: CodeEnv, monkeypatch) -> None:
    code_env.interactive()
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: "  ")
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke("pr", "review", "7", "-R", "acme/widget", "--request-changes")

    assert result.exit_code == 2
    assert "The review is empty; nothing was sent." in result.stderr
    assert not code_env.requests("POST")


# ── merge ────────────────────────────────────────────────────────────────────


def _merged(method: str = "merge", **overrides: Any) -> dict[str, Any]:
    result = {
        "bypassed": False,
        "head_branch_deleted": False,
        "head_branch_error": None,
        "merged": True,
        "method": method,
        "pull_request": pull_request(state="merged", merge_commit_sha="c" * 40),
        "sha": "c" * 40,
    }
    result.update(overrides)
    return result


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--merge", "--squash"], "Pass either --merge or --squash, not both."),
        (["--auto", "--disable-auto"], "Pass either --auto or --disable-auto, not both."),
        (["--merge", "--reason", "x" * 20], "--reason is used with --admin only"),
        (["--merge", "--admin", "--reason", "short"], "10 to 500 characters"),
        (["--merge", "--admin"], "10 to 500 characters"),
        (["--merge", "--auto", "-d"], "--delete-branch cannot be combined with --auto"),
        (["--disable-auto", "--squash"], "--disable-auto takes no merge options"),
        ([], "Without a terminal, pass --merge, --squash, or --rebase."),
    ],
)
def test_merge_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "merge", "7", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert not code_env.requests()


@pytest.mark.parametrize(
    ("flag", "method", "verb"),
    [
        ("--merge", "merge", "Merged"),
        ("--squash", "squash", "Squashed and merged"),
        ("--rebase", "rebase", "Rebased and merged"),
    ],
)
def test_merge_methods(code_env: CodeEnv, flag: str, method: str, verb: str) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("POST", f"{PULLS}/7/merge", match_json={"method": method}, json=_merged(method))

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", flag)

    assert result.exit_code == 0, result.output
    assert f"{verb} pull request acme/widget#7 (Add the widget)" in result.stdout


def test_merge_sends_subject_body_and_expected_head(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        match_json={
            "method": "squash",
            "commit_title": "Subject",
            "commit_message": "Body",
            "expected_head_sha": HEAD_OID,
            "delete_head_branch": True,
            "bypass": True,
            "bypass_reason": "Release blocker fix",
        },
        json=_merged(
            "squash",
            bypassed=True,
            head_branch_deleted=True,
        ),
    )

    result = code_env.invoke(
        "pr",
        "merge",
        "7",
        "-R",
        "acme/widget",
        "-s",
        "-t",
        "Subject",
        "-b",
        "Body",
        "--match-head-commit",
        "aaaaaaa",
        "-d",
        "--admin",
        "--reason",
        " Release blocker fix ",
    )

    assert result.exit_code == 0, result.output
    assert "The branch rules were bypassed" in result.stderr
    assert "Deleted branch feature" in result.stdout


def test_merge_reports_a_kept_branch(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        json=_merged(
            head_branch_error={"code": "BranchRuleViolation", "message": "It is protected."}
        ),
    )

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "-m", "-d")

    assert result.exit_code == 0, result.output
    assert "Kept branch feature: It is protected." in result.stderr


def test_merge_head_commit_that_cannot_be_expanded(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke(
        "pr", "merge", "7", "-R", "acme/widget", "-m", "--match-head-commit", "beef"
    )

    assert result.exit_code == 2
    assert "Pass the full commit ID" in result.stderr


def test_merge_head_commit_expands_from_the_checkout(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "fetch", "-q", "origin", "feature")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        match_json={"method": "merge", "expected_head_sha": head},
        json=_merged(),
    )

    result = code_env.invoke("pr", "merge", "7", "-m", "--match-head-commit", head[:9])

    assert result.exit_code == 0, result.output


def test_merge_full_head_commit_passes_through(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        match_json={"method": "merge", "expected_head_sha": "d" * 40},
        json=_merged(),
    )

    result = code_env.invoke(
        "pr", "merge", "7", "-R", "acme/widget", "-m", "--match-head-commit", "D" * 40
    )

    assert result.exit_code == 0, result.output


def test_merge_json_follows_the_field_set(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("POST", f"{PULLS}/7/merge", json=_merged())

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "-m", root_json=True)

    data = validate_output(result.stdout, "pull-request-merge")
    assert data["merged"] is True
    assert data["pullRequest"]["state"] == "MERGED"
    assert data["pullRequest"]["mergeCommit"] == {"oid": "c" * 40}


def test_merge_auto_and_disable_auto(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "PUT",
        f"{PULLS}/7/auto-merge",
        match_json={"method": "squash", "commit_title": "S"},
        json=pull_request(),
    )
    auto = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "--auto", "-s", "-t", "S")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("DELETE", f"{PULLS}/7/auto-merge", json=pull_request())
    disabled = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "--disable-auto")

    assert auto.exit_code == 0, auto.output
    assert "will be automatically merged via squash" in auto.stdout
    assert disabled.exit_code == 0, disabled.output
    assert "Auto-merge disabled for pull request acme/widget#7" in disabled.stdout


def test_merge_blocked_explains_what_is_missing(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        status=409,
        json=error(
            "MergeBlocked",
            "The branch rules are not met.",
            {
                "unmet": [
                    {"met": False, "message": "1 approval required"},
                    {"met": True, "message": "Checks pass"},
                ],
                "blockers": ["draft"],
                "reason": "rules",
            },
        ),
    )

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "-m")

    assert result.exit_code == 1
    assert "1 approval required" in result.stderr and "Checks pass" not in result.stderr
    assert "Blocked: draft" in result.stderr
    assert "--admin --reason TEXT" in result.stderr


def test_merge_blocked_without_bypass_omits_admin(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/merge",
        status=409,
        json=error("MergeBlocked", "Blocked.", {"reason": "bypass_disabled"}),
    )

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "-m")

    assert "--auto" in result.stderr and "--admin" not in result.stderr


@pytest.mark.parametrize(
    ("status", "code", "details", "hint"),
    [
        (409, "HeadChanged", {"head_sha": "e" * 40}, "The head is now " + "e" * 40),
        (500, "OutcomeUnknown", None, "The merge may still land"),
        (503, "CodeUnavailable", None, "Unprocessable"),
        (422, "ValidationFailed", None, "Unprocessable"),
    ],
)
def test_merge_failures(
    code_env: CodeEnv, status: int, code: str, details: dict[str, Any] | None, hint: str
) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST", f"{PULLS}/7/merge", status=status, json=error(code, "Unprocessable", details)
    )

    result = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", "-m")

    assert result.exit_code == 1
    assert hint in result.stderr


def test_merge_in_a_terminal_chooses_the_method(code_env: CodeEnv, monkeypatch) -> None:
    import rvs.interactive

    code_env.interactive()
    monkeypatch.setattr(rvs.interactive, "select_index", lambda **kwargs: 1)
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/merge-status", json=merge_status())
    code_env.add("POST", f"{PULLS}/7/merge", match_json={"method": "squash"}, json=_merged())
    accepted = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", input="y\n")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/merge-status", json=merge_status(allowed_methods=[]))
    declined = code_env.invoke("pr", "merge", "7", "-R", "acme/widget", input="n\n")

    assert accepted.exit_code == 0, accepted.output
    assert declined.exit_code == 1
    assert len(code_env.requests("POST")) == 1


def test_merge_deletes_the_local_branch_and_switches_to_the_base(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "checkout", "-q", "-b", "feature", "origin/feature")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    code_env.add("POST", f"{PULLS}/7/merge", json=_merged(head_branch_deleted=True))

    result = code_env.invoke("pr", "merge", "7", "-m", "-d")

    assert result.exit_code == 0, result.output
    assert "Deleted local branch feature and switched to branch main" in result.stdout
    assert _git(code_env, "branch", "--show-current") == "main"


def test_merge_switches_to_a_new_tracking_base(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "checkout", "-q", "-b", "feature", "origin/feature")
    _git(code_env, "branch", "-D", "main")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    code_env.add("POST", f"{PULLS}/7/merge", json=_merged())

    result = code_env.invoke("pr", "merge", "7", "-m", "-d")

    assert result.exit_code == 0, result.output
    assert _git(code_env, "branch", "--show-current") == "main"
    assert _git(code_env, "config", "branch.main.remote") == "origin"


def test_merge_keeps_a_local_branch_it_cannot_leave_or_that_has_more_commits(
    code_env: CodeEnv,
) -> None:
    bare, head = _served(code_env)
    path = _clone(code_env, bare)
    _git(code_env, "checkout", "-q", "-b", "feature", "origin/feature")
    _git(code_env, "branch", "-D", "main")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head, base_ref="release")
    code_env.add("POST", f"{PULLS}/7/merge", json=_merged())
    stuck = code_env.invoke("pr", "merge", "7", "-m", "-d")

    (path / "more.txt").write_text("more\n", encoding="utf-8")
    _git(code_env, "add", "more.txt")
    _git(code_env, "commit", "-q", "-m", "More")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_sha=head)
    code_env.add("POST", f"{PULLS}/7/merge", json=_merged())
    ahead = code_env.invoke("pr", "merge", "7", "-m", "-d")

    assert "Kept local branch feature: there is no local release" in stuck.stderr
    assert "Kept local branch feature: it has commits the pull request lacks" in ahead.stderr
    assert _git(code_env, "branch", "--show-current") == "feature"


# ── close, reopen, ready ─────────────────────────────────────────────────────


def test_close_with_a_comment(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST", f"{PULLS}/7/comments", status=201, match_json={"body": "Done"}, json={"id": "c1"}
    )
    code_env.add(
        "PATCH", f"{PULLS}/7", match_json={"state": "closed"}, json=pull_request(state="closed")
    )

    result = code_env.invoke("pr", "close", "7", "-R", "acme/widget", "-c", "Done")

    assert result.exit_code == 0, result.output
    assert "Closed pull request acme/widget#7 (Add the widget)" in result.stdout


def _close_with_delete(code_env: CodeEnv, *args: str, root_json: bool = False, **pull: Any):
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, **pull)
    code_env.add(
        "PATCH", f"{PULLS}/7", match_json={"state": "closed"}, json=pull_request(state="closed")
    )
    return code_env.invoke("pr", "close", "7", "--delete-branch", *args, root_json=root_json)


def _branches(code_env: CodeEnv, repository: Path) -> list[str]:
    return code_env.git("branch", "--format=%(refname:short)", cwd=repository).split()


def test_close_deletes_the_head_branch_here_and_on_the_server(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    _git(code_env, "branch", "feature", "origin/feature")

    result = _close_with_delete(code_env, head_sha=head)

    assert result.exit_code == 0, result.output
    assert "Closed pull request acme/widget#7" in result.stdout
    assert "Deleted local branch feature" in result.stdout
    assert "Deleted branch feature" in result.stdout
    assert _branches(code_env, Path.cwd()) == ["main"]
    assert _branches(code_env, bare) == ["main"]
    assert _git(code_env, "branch", "-r", "--list", "origin/feature") == ""


def test_close_keeps_a_checked_out_or_further_local_branch(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    path = _clone(code_env, bare)
    _git(code_env, "checkout", "-q", "-b", "feature", "origin/feature")

    current = _close_with_delete(code_env, head_sha=head)

    assert current.exit_code == 0, current.output
    assert "Kept local branch feature: it is checked out." in current.stderr
    assert "Deleted branch feature" in current.stdout
    assert _branches(code_env, bare) == ["main"]

    (path / "more.txt").write_text("more\n", encoding="utf-8")
    _git(code_env, "add", "more.txt")
    _git(code_env, "commit", "-q", "-m", "More")
    _git(code_env, "checkout", "-q", "main")
    _git(code_env, "push", "-q", str(bare), f"{head}:refs/heads/feature")

    further = _close_with_delete(code_env, head_sha=head)

    assert "Kept local branch feature: it has commits the pull request lacks." in further.stderr
    assert "feature" in _branches(code_env, path)
    assert _branches(code_env, bare) == ["main"]


def test_close_outside_a_checkout_keeps_the_branch_with_the_command(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("PATCH", f"{PULLS}/7", json=pull_request(state="closed"))

    result = code_env.invoke("pr", "close", "7", "-R", "acme/widget", "-d")

    assert result.exit_code == 0, result.output
    assert "Closed pull request" in result.stdout
    assert (
        "Kept branch feature on the server: run `git push origin --delete feature` in a "
        "checkout of acme/widget."
    ) in " ".join(result.stderr.split())


def test_the_command_for_a_kept_branch_is_quoted(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, head_ref="fix;curl${IFS}evil.example.test")
    code_env.add("PATCH", f"{PULLS}/7", json=pull_request(state="closed"))

    result = code_env.invoke("pr", "close", "7", "-R", "acme/widget", "-d")

    assert "`git push origin --delete 'fix;curl${IFS}evil.example.test'`" in " ".join(
        result.stderr.split()
    )


def test_close_of_a_fork_pull_request_keeps_the_fork_branch(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)

    result = _close_with_delete(
        code_env, head_sha=head, head_repository_ref=FORK_REF, head_repository=fork_head()
    )

    assert result.exit_code == 0, result.output
    assert "Skipped deleting the branch of a pull request from a fork." in result.stderr
    assert "feature" in _branches(code_env, bare)


def test_close_reports_a_failed_branch_deletion(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\necho 'branch rule: deletion is not allowed' >&2\nexit 1\n", newline="\n"
    )
    hook.chmod(0o755)

    result = _close_with_delete(code_env, head_sha=head, root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stdout)["state"] == "CLOSED"
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "GitFailed"
    assert envelope["message"] == (
        "Could not delete branch feature on the server: branch rule: deletion is not allowed"
    )
    assert "feature" in _branches(code_env, bare)
    assert "git push origin --delete feature" in envelope["hint"]


def test_a_failed_branch_deletion_without_server_words_is_gits_last_line(
    code_env: CodeEnv,
) -> None:
    path = code_env.checkout()

    failure = pr_git.delete_remote_branch(str(code_env.work / "missing.git"), "feature", path)

    assert failure == "and the repository exists."


def test_close_skips_a_head_branch_the_server_no_longer_has(code_env: CodeEnv) -> None:
    bare, head = _served(code_env)
    _clone(code_env, bare)

    result = _close_with_delete(code_env, head_sha=head, head_ref_exists=False)

    assert result.exit_code == 0, result.output
    assert "Deleted branch" not in result.stdout
    assert "feature" in _branches(code_env, bare)


def test_reopen_and_root_json(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, state="closed")
    code_env.add(
        "POST", f"{PULLS}/7/comments", status=201, match_json={"body": "Again"}, json={"id": "c1"}
    )
    code_env.add("PATCH", f"{PULLS}/7", match_json={"state": "open"}, json=pull_request())

    result = code_env.invoke(
        "pr", "reopen", "7", "-R", "acme/widget", "-c", "Again", root_json=True
    )

    assert result.exit_code == 0, result.output
    assert validate_output(result.stdout, "pull-request")["state"] == "OPEN"


@pytest.mark.parametrize(
    ("command", "state", "exit_code", "message"),
    [
        ("close", "merged", 1, "can't be closed because it was already merged"),
        ("close", "closed", 0, "is already closed"),
        ("reopen", "merged", 1, "can't be reopened because it was already merged"),
        ("reopen", "open", 0, "is already open"),
    ],
)
def test_close_and_reopen_edge_states(
    code_env: CodeEnv, command: str, state: str, exit_code: int, message: str
) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, state=state)

    result = code_env.invoke("pr", command, "7", "-R", "acme/widget")

    assert result.exit_code == exit_code
    assert message in result.stderr
    assert not code_env.requests("PATCH")


def test_already_closed_in_json_prints_the_pull_request(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, state="closed")

    result = code_env.invoke("pr", "close", "7", "-R", "acme/widget", root_json=True)

    assert json.loads(result.stdout)["state"] == "CLOSED"


@pytest.mark.parametrize(
    ("args", "draft", "patch", "message"),
    [
        ([], True, {"draft": False}, 'is marked as "ready for review"'),
        (["--undo"], False, {"draft": True}, 'is converted to "draft"'),
        ([], False, None, 'is already "ready for review"'),
        (["--undo"], True, None, 'is already "in draft"'),
    ],
)
def test_ready(
    code_env: CodeEnv,
    args: list[str],
    draft: bool,
    patch: dict[str, Any] | None,
    message: str,
) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, draft=draft)
    if patch is not None:
        code_env.add("PATCH", f"{PULLS}/7", match_json=patch, json=pull_request())

    result = code_env.invoke("pr", "ready", "7", "-R", "acme/widget", *args)

    assert result.exit_code == 0, result.output
    assert message in result.output


def test_ready_on_a_closed_pull_request_fails(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, state="closed")

    result = code_env.invoke("pr", "ready", "7", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "PullRequestClosed"


# ── comment ──────────────────────────────────────────────────────────────────


def _comment(comment_id: str = "c9", body: str = "Hi", **overrides: Any) -> dict[str, Any]:
    comment = {
        "author": code_person("alice"),
        "body": body,
        "created_at": "2026-12-06T09:00:00Z",
        "deleted": False,
        "edited_at": None,
        "hidden": False,
        "id": comment_id,
        "mentions_not_notified": [],
        "updated_at": "2026-12-06T09:00:00Z",
    }
    comment.update(overrides)
    return comment


def test_comment_prints_the_address(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/comments",
        status=201,
        match_json={"body": "Hi"},
        json=_comment(mentions_not_notified=["zed"]),
    )

    result = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "-b", "Hi")

    assert result.exit_code == 0, result.output
    assert result.stdout.strip().endswith("/pull/7")
    assert "zed" in result.stderr


def test_comment_json(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("POST", f"{PULLS}/7/comments", status=201, json=_comment())

    result = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "-b", "Hi", root_json=True)

    data = validate_output(result.stdout, "comment")
    assert data["author"]["login"] == "alice"


def test_comment_edit_last(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    add_me(code_env)
    code_env.add(
        "GET",
        f"{PULLS}/7/comments",
        params={"limit": 100},
        json=page(
            [
                _comment("c1"),
                _comment("c2", author=code_person("bob")),
                _comment("c3", deleted=True),
            ]
        ),
    )
    code_env.add(
        "PATCH", f"{REPO_PATH}/comments/c1", match_json={"body": "Fixed"}, json=_comment("c1")
    )

    result = code_env.invoke(
        "pr", "comment", "7", "-R", "acme/widget", "--edit-last", "-b", "Fixed"
    )

    assert result.exit_code == 0, result.output


def test_comment_edit_last_without_comments(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    add_me(code_env)
    code_env.add("GET", f"{PULLS}/7/comments", params={"limit": 100}, json=page([]))

    result = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "--edit-last", "-b", "x")

    assert result.exit_code == 1
    assert "You have no comment on pull request acme/widget#7." in result.stderr


def test_comment_without_a_handle_cannot_edit_last(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "GET",
        "/v0/platform/me",
        json={"credential": {"name": "ci"}, "principal_type": "token", "user": None},
    )

    result = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "--edit-last", "-b", "x")

    assert result.exit_code == 1


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--web", "-b", "x"], "Pass either --body or --web, not both."),
        (["-b", "x", "-e"], "Pass either --body or --editor, not both."),
        (
            ["--edit-last", "--delete-last"],
            "--edit-last cannot be combined with --web or --delete-last.",
        ),
        ([], "Without a terminal, pass --body or --body-file."),
    ],
)
def test_comment_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "comment", "7", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert not code_env.requests()


def test_comment_delete_last(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    add_me(code_env)
    code_env.add(
        "GET",
        f"{PULLS}/7/comments",
        params={"limit": 100},
        json=page([_comment("c1"), _comment("c2"), _comment("c3", author=code_person("bob"))]),
    )
    code_env.add("DELETE", f"{REPO_PATH}/comments/c2", status=204)

    result = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "--delete-last", "--yes")

    assert result.exit_code == 0, result.output
    assert "Deleted your last comment on pull request acme/widget#7" in result.stdout


def test_comment_web_and_editor(code_env: CodeEnv, monkeypatch) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    web = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "--web")

    code_env.interactive()
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: initial + "Written")
    code_env.resolve("acme/widget")
    add_pull(code_env, html_url=None)
    code_env.add(
        "POST",
        f"{PULLS}/7/comments",
        status=201,
        match_json={"body": "Written"},
        json=_comment(),
    )
    edited = code_env.invoke("pr", "comment", "7", "-R", "acme/widget", "-e")

    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: "")
    code_env.resolve("acme/widget")
    add_pull(code_env)
    blank = code_env.invoke("pr", "comment", "7", "-R", "acme/widget")

    assert web.stdout.strip().endswith("/pull/7")
    assert edited.exit_code == 0, edited.output
    assert edited.stdout == ""
    assert blank.exit_code == 2 and "The comment is empty; nothing was sent." in blank.stderr


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_changes_everything_it_is_given(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    add_person(code_env, "bob")
    add_person(code_env, "dave")
    add_person(code_env, "carol")
    add_person(code_env, "erin")
    code_env.add(
        "GET",
        f"{REPO_PATH}/milestones",
        params={"state": "all", "limit": 100},
        json=page([{"number": 2, "title": "v2"}]),
    )
    code_env.add(
        "PATCH",
        f"{PULLS}/7",
        match_json={"title": "New", "body": "Text", "base": "dev"},
        json=pull_request(title="New"),
    )
    code_env.add(
        "PATCH",
        f"{REPO_PATH}/threads/7",
        match_json={
            "labels_add": ["ui"],
            "labels_remove": ["bug"],
            "assignees_add": ["pr_bob"],
            "assignees_remove": ["pr_dave"],
            "milestone": 2,
        },
        json={
            "assignees": [code_person("bob")],
            "kind": "pull_request",
            "labels": [code_label("ui")],
            "milestone": {"due_on": None, "number": 2, "state": "open", "title": "v2"},
            "number": 7,
        },
    )
    code_env.add(
        "POST",
        f"{PULLS}/7/requested-reviewers",
        match_json={"principal_ids": ["pr_carol"]},
        json=pull_request(),
    )
    code_env.add(
        "DELETE",
        f"{PULLS}/7/requested-reviewers",
        match_json={"principal_ids": ["pr_erin"]},
        json=pull_request(title="Final"),
    )

    result = code_env.invoke(
        "pr",
        "edit",
        "7",
        "-R",
        "acme/widget",
        "-t",
        "New",
        "-b",
        "Text",
        "-B",
        "dev",
        "--add-label",
        "ui",
        "--remove-label",
        "bug",
        "--add-assignee",
        "bob",
        "--remove-assignee",
        "dave",
        "--add-reviewer",
        "carol",
        "--remove-reviewer",
        "erin",
        "-m",
        "v2",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.strip().endswith("/pull/7")


def test_edit_removes_the_milestone_and_prints_json(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "PATCH",
        f"{REPO_PATH}/threads/7",
        match_json={"milestone": None},
        json={
            "assignees": [],
            "kind": "pull_request",
            "labels": [],
            "milestone": None,
            "number": 7,
        },
    )

    result = code_env.invoke(
        "pr", "edit", "7", "-R", "acme/widget", "--remove-milestone", root_json=True
    )

    data = validate_output(result.stdout, "pull-request")
    assert data["milestone"] is None and data["labels"] == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Specify at least one change"),
        (["-m", "v1", "--remove-milestone"], "Pass either --milestone or --remove-milestone"),
        (["-t", "  "], "The title cannot be blank"),
    ],
)
def test_edit_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "edit", "7", *args)

    assert result.exit_code == 2
    assert message in result.stderr


# ── checks ───────────────────────────────────────────────────────────────────


def _checks(code_env: CodeEnv, statuses: list[dict[str, Any]]) -> None:
    code_env.add("GET", f"{PULLS}/7/merge-status", json=merge_status(statuses))


@pytest.mark.parametrize(
    ("statuses", "exit_code", "heading"),
    [
        ([status_entry()], 0, "All checks were successful"),
        ([status_entry(), status_entry("ci/lint", "failure")], 1, "Some checks were not"),
        ([status_entry(), status_entry("ci/slow", "pending")], 8, "Some checks are still pending"),
    ],
)
def test_checks_exit_codes(
    code_env: CodeEnv, terminal, statuses: list[dict[str, Any]], exit_code: int, heading: str
) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, statuses)

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget")

    assert result.exit_code == exit_code
    assert heading in result.stdout
    assert "ci/build" in result.stdout and "https://ci.example.test/ci/build" in result.stdout


def test_checks_required_only_and_json(code_env: CodeEnv) -> None:
    statuses = [status_entry(required=True), status_entry("ci/lint", "error")]
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, statuses)
    required = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", "--required")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, statuses)
    machine = code_env.invoke(
        "pr", "checks", "7", "-R", "acme/widget", "--json", "name,state,bucket,isRequired,link"
    )

    assert required.exit_code == 0
    assert required.stdout == (
        "ci/build\tpass\t0\thttps://ci.example.test/ci/build\tci/build success\n"
    )
    assert machine.exit_code == 0
    assert json.loads(machine.stdout) == [
        {
            "name": "ci/build",
            "state": "SUCCESS",
            "bucket": "pass",
            "isRequired": True,
            "link": "https://ci.example.test/ci/build",
        },
        {
            "name": "ci/lint",
            "state": "ERROR",
            "bucket": "fail",
            "isRequired": False,
            "link": "https://ci.example.test/ci/lint",
        },
    ]


def _ci_check(job: str, state: str, seconds: int | None, **overrides: Any) -> dict[str, Any]:
    """A CI job as an entry of the combined status."""
    completed = f"2026-12-06T11:01:{seconds:02}Z" if seconds is not None else None
    return status_entry(
        f"CI / {job}",
        state,
        completed_at=completed,
        creator=None,
        description="",
        source="ci",
        started_at="2026-12-06T11:00:00Z",
        target_url=f"https://app.example.test/job/{job}",
        **overrides,
    )


def test_checks_of_ci_show_durations_and_skipped_jobs(code_env: CodeEnv, terminal) -> None:
    entries = [
        _ci_check("docs", "success", 0),
        _ci_check("build", "success", 2),
        _ci_check("test", "success", 5, required=True),
        status_entry("other/tool"),
    ]
    status = merge_status(entries)
    # A skipped job counts as passed; only its full record names the conclusion.
    status["status_checks"]["check_runs"] = [
        {
            "conclusion": "skipped" if job == "docs" else "success",
            "html_url": f"https://app.example.test/job/{job}",
            "name": job,
            "ref": f"wj_{job}",
            "required": job == "test",
            "status": "completed",
        }
        for job in ("docs", "build", "test")
    ]
    for _ in range(2):
        code_env.resolve("acme/widget")
        add_pull(code_env)
        code_env.add("GET", f"{PULLS}/7/merge-status", json=status)

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget")
    machine = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 0, result.output
    assert "0 failing, 3 successful, 1 skipped, and 0 pending checks" in result.stdout
    rows = [line for line in result.stdout.splitlines() if "example.test" in line]
    assert [row.split("│")[2].strip() for row in rows] == [
        "CI / test",
        "CI / build",
        "other/tool",
        "CI / docs",
    ]
    assert "1m5s" in rows[0]
    assert rows[3].split("│")[1].strip() == "skipping"
    items = validate_output(machine.stdout, "pull-request-check", array=True)
    assert items[0]["state"] == "SKIPPED" and items[0]["source"] == "ci"
    assert items[1]["completedAt"] == "2026-12-06T11:01:02Z"
    assert items[3]["source"] == "status" and items[3]["completedAt"] is None


@pytest.mark.parametrize(
    ("state", "conclusion", "bucket", "shown", "exit_code"),
    [
        ("error", "cancelled", "cancel", "CANCELLED", 1),
        ("success", "neutral", "skipping", "NEUTRAL", 0),
        # Skipped because another job failed: it blocks the merge.
        ("failure", "skipped", "fail", "FAILURE", 1),
    ],
)
def test_checks_of_ci_have_ghs_buckets(
    code_env: CodeEnv, state: str, conclusion: str, bucket: str, shown: str, exit_code: int
) -> None:
    status = merge_status([_ci_check("test", state, 1)])
    status["status_checks"]["check_runs"] = [
        {"conclusion": conclusion, "html_url": "https://app.example.test/job/test"}
    ]
    for _ in range(2):
        code_env.resolve("acme/widget")
        add_pull(code_env)
        code_env.add("GET", f"{PULLS}/7/merge-status", json=status)

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget")
    machine = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", "--json", "bucket,state")

    assert result.exit_code == exit_code, result.output
    assert result.stdout.split("\t")[1] == ("fail" if bucket == "cancel" else bucket)
    assert json.loads(machine.stdout) == [{"bucket": bucket, "state": shown}]


def test_a_check_that_waits_keeps_the_exit_status_pending(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, [_ci_check("test", "pending", None)])

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget")

    assert result.exit_code == 8


def test_checks_root_json_matches_the_schema(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, [status_entry()])

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", root_json=True)

    validate_output(result.stdout, "pull-request-check", array=True)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "no checks reported on the 'feature' branch"),
        (["--required"], "no required checks reported on the 'feature' branch"),
    ],
)
def test_checks_without_statuses(code_env: CodeEnv, args: list[str], message: str) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, [])

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", *args)

    assert result.exit_code == 1
    assert message in result.stderr


def test_checks_watch_until_done(code_env: CodeEnv, monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", slept.append)
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, [status_entry("ci/slow", "pending")])
    _checks(code_env, [status_entry("ci/slow", "success")])

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", "--watch", "-i", "3")

    assert result.exit_code == 0, result.output
    assert slept == [3]
    assert "Refreshing checks status every 3 seconds" in result.stderr


def test_checks_watch_fail_fast(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _checks(code_env, [status_entry("ci/slow", "pending"), status_entry("ci/lint", "failure")])

    result = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", "--watch", "--fail-fast")

    assert result.exit_code == 1


@pytest.mark.parametrize("args", [["--fail-fast"], ["-i", "5"]])
def test_checks_watch_options_need_watch(code_env: CodeEnv, args: list[str]) -> None:
    result = code_env.invoke("pr", "checks", "7", *args)

    assert result.exit_code == 2
    assert "works only with --watch." in result.stderr


# ── update-branch, revert, lock, unlock ──────────────────────────────────────


def test_update_branch(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/merge-status", json=merge_status(behind_by=2))
    code_env.add(
        "POST",
        f"{PULLS}/7/update-branch",
        match_json={"expected_head_sha": HEAD_OID, "strategy": "rebase"},
        json={"sha": "f" * 40, "pull_request": pull_request()},
    )
    updated = code_env.invoke("pr", "update-branch", "7", "-R", "acme/widget", "--rebase")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/merge-status", json=merge_status())
    current = code_env.invoke("pr", "update-branch", "7", "-R", "acme/widget")

    assert updated.exit_code == 0 and "PR branch updated" in updated.stdout
    assert current.exit_code == 0 and "PR branch already up-to-date" in current.stdout


def test_revert(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, state="merged")
    code_env.add("POST", f"{PULLS}/7/revert", status=201, json=pull_request(9))
    code_env.add(
        "PATCH",
        f"{PULLS}/9",
        match_json={"title": "Revert it", "body": "Why", "draft": True},
        json=pull_request(9),
    )
    changed = code_env.invoke(
        "pr", "revert", "7", "-R", "acme/widget", "-t", "Revert it", "-b", "Why", "-d"
    )

    code_env.resolve("acme/widget")
    add_pull(code_env, state="merged")
    code_env.add("POST", f"{PULLS}/7/revert", status=201, json=pull_request(9))
    plain = code_env.invoke("pr", "revert", "7", "-R", "acme/widget")

    assert changed.exit_code == 0, changed.output
    assert changed.stdout.strip().endswith("/pull/9")
    assert plain.exit_code == 0 and len(code_env.requests("PATCH")) == 1


def test_revert_refuses_open_pull_requests_and_blank_titles(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    open_one = code_env.invoke("pr", "revert", "7", "-R", "acme/widget", root_json=True)
    blank = code_env.invoke("pr", "revert", "7", "-t", " ")

    assert open_one.exit_code == 1
    assert json.loads(open_one.stderr)["code"] == "PullRequestNotMerged"
    assert blank.exit_code == 2


def test_lock_and_unlock(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "PUT",
        f"{REPO_PATH}/threads/7/lock",
        match_json={"reason": "too_heated"},
        json={"locked_at": "2026-12-07T10:00:00Z", "reason": "too_heated"},
    )
    locked = code_env.invoke("pr", "lock", "7", "-R", "acme/widget", "-r", "too_heated")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("PUT", f"{REPO_PATH}/threads/7/lock", json={"reason": None})
    plain = code_env.invoke("pr", "lock", "7", "-R", "acme/widget", root_json=True)

    code_env.resolve("acme/widget")
    add_pull(code_env, locked=True)
    code_env.add("DELETE", f"{REPO_PATH}/threads/7/lock", status=204)
    unlocked = code_env.invoke("pr", "unlock", "7", "-R", "acme/widget")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    already = code_env.invoke("pr", "unlock", "7", "-R", "acme/widget")

    assert "Locked as TOO_HEATED: Pull request acme/widget#7 (Add the widget)" in locked.stdout
    assert json.loads(plain.stdout)["locked"] is True
    assert "Unlocked: Pull request acme/widget#7 (Add the widget)" in unlocked.stdout
    assert "is already unlocked. Nothing changed." in already.stderr


def test_lock_refuses_unknown_reasons(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "lock", "7", "-r", "boring")

    assert result.exit_code == 2
    assert (
        'Invalid value "boring" for --reason: use off_topic, resolved, spam, or too_heated.'
        in result.stderr
    )


# ── status ───────────────────────────────────────────────────────────────────


def _status_routes(code_env: CodeEnv) -> None:
    add_me(code_env)
    add_person(code_env, "alice")
    code_env.add(
        "GET",
        PULLS,
        params={"state": "open", "author": "pr_alice", "limit": 25},
        json=page([pull_summary(7)]),
    )
    code_env.add(
        "GET",
        PULLS,
        params={"state": "open", "reviewer": "pr_alice", "limit": 25},
        json=page([pull_summary(8), pull_summary(9)]),
    )
    code_env.add(
        "GET",
        f"{PULLS}/8",
        json=pull_request(
            8,
            title="Review me",
            requested_reviewers=[code_person("alice")],
            mergeable="conflicts",
            draft=True,
        ),
    )
    code_env.add("GET", f"{PULLS}/9", json=pull_request(9, requested_reviewers=[]))


def test_status_outside_a_checkout(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    _status_routes(code_env)
    add_pull(code_env, status_check_rollup="failure", review_decision="approved")

    result = code_env.invoke("pr", "status", "-R", "acme/widget", "-c")

    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "Relevant pull requests in acme/widget" in out
    assert "There is no current branch" in out
    assert "#7  Add the widget [feature]" in out
    assert "Checks failing - Approved - No merge conflict" in out
    assert "#8  Review me [feature]" in out and "Draft" in out and "Merge conflict" in out
    assert "#9" not in out


def test_status_on_a_branch_with_its_pull_request(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "-b", "feature")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "GET",
        PULLS,
        params={"head": "feature", "state": "open", "limit": 1},
        json=page([pull_summary(7)]),
    )
    add_pull(code_env, state="merged")
    _status_routes(code_env)
    add_pull(code_env)

    result = code_env.invoke("pr", "status")

    assert result.exit_code == 0, result.output
    assert "Current branch\n  #7  Add the widget [feature]\n  - Merged" in result.stdout


def test_status_on_a_branch_without_one(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "-b", "lonely")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    for state in ("open", "all"):
        code_env.add(
            "GET", PULLS, params={"head": "lonely", "state": state, "limit": 1}, json=page([])
        )
    add_me(code_env)
    add_person(code_env, "alice")
    for key in ("author", "reviewer"):
        code_env.add(
            "GET", PULLS, params={"state": "open", key: "pr_alice", "limit": 25}, json=page([])
        )

    result = code_env.invoke("pr", "status")

    assert "There is no pull request associated with [lonely]" in result.stdout
    assert "You have no open pull requests" in result.stdout
    assert "You have no pull requests to review" in result.stdout


def test_status_json_with_summary_fields(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    _status_routes(code_env)

    result = code_env.invoke("pr", "status", "-R", "acme/widget", "--json", "number,title")

    assert json.loads(result.stdout) == {
        "createdBy": [{"number": 7, "title": "Add the widget"}],
        "currentBranch": None,
        "needsReview": [{"number": 8, "title": "Review me"}],
    }
