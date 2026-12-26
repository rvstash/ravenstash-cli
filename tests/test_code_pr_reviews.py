"""`rvs code pr review view|dismiss` and `rvs code pr review-comment list|view|reply`."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from code_pr_support import PULLS, REPO_PATH, add_pull, code_person, pull_summary
from code_support import CODE_META, INTERNAL_HOST, error, page, validate_output


if TYPE_CHECKING:
    from code_support import CodeEnv


ORIGIN = f"{INTERNAL_HOST}/acme/widget.git"
COMMIT = "c" * 40
ORIGINAL = "d" * 40


def code_review(review_id: str = "rv_1", **overrides: Any) -> dict[str, Any]:
    review = {
        "author": code_person("bob"),
        "body": "Looks good.\nOne nit.",
        "body_html": "<p>Looks good.</p>",
        "comments_count": 2,
        "commit_oid": COMMIT,
        "created_at": "2026-12-18T09:00:00Z",
        "dismissal_reason": None,
        "dismissed": False,
        "dismissed_at": None,
        "dismissed_by": None,
        "id": review_id,
        "mentions_not_notified": [],
        "state": "approved",
        "submitted_at": "2026-12-18T10:00:00Z",
    }
    review.update(overrides)
    return review


def line_comment(comment_id: str = "rc_1", **overrides: Any) -> dict[str, Any]:
    comment = {
        "author": code_person("carol"),
        "body": "Rename this.\nIt reads oddly.",
        "body_html": "<p>Rename this.</p>",
        "commit_oid": COMMIT,
        "created_at": "2026-12-18T11:00:00Z",
        "deleted": False,
        "edited_at": None,
        "id": comment_id,
        "line": 12,
        "mentions_not_notified": [],
        "original_commit_oid": ORIGINAL,
        "original_line": 10,
        "original_start_line": None,
        "outdated": False,
        "path": "src/app.py",
        "pull_request_number": 7,
        "resolved": False,
        "review_id": "rv_1",
        "side": "head",
        "start_line": None,
        "thread_id": "th_1",
    }
    comment.update(overrides)
    return comment


def _repository(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")


def _without(feature: str, code_env: CodeEnv) -> None:
    features = [name for name in CODE_META["features"] if name != feature]
    code_env.write_profile(code_meta={**CODE_META, "features": features})


# ── pr review view ───────────────────────────────────────────────────────────


def test_review_view_prints_the_review(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/reviews/rv_1", json=code_review())

    result = code_env.invoke("pr", "review", "view", "7", "rv_1", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "bob approved acme/widget#7 • 2026-12-18 10:00 UTC" in text
    assert "APPROVED" in text
    assert "cccccccccccc" in text
    assert "  Looks good." in text
    assert "  One nit." in text
    assert "code pr review-comment list 7" in result.stderr


def test_review_view_without_a_date_prints_no_bullet(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    review = {**code_review(), "submitted_at": None, "created_at": None}
    code_env.add("GET", f"{PULLS}/7/reviews/rv_1", json=review)

    result = code_env.invoke("pr", "review", "view", "7", "rv_1", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == "bob approved acme/widget#7"


def test_review_view_of_a_dismissed_review(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    review = code_review(
        state="changes_requested",
        dismissed=True,
        dismissed_by=code_person("dave"),
        dismissed_at="2026-12-18T12:00:00Z",
        dismissal_reason="Stale after the rebase.",
        comments_count=0,
        body="",
    )
    code_env.add("GET", f"{PULLS}/7/reviews/rv_1", json=review)

    result = code_env.invoke("pr", "review", "view", "7", "rv_1", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "DISMISSED" in result.stdout
    assert "by dave • 2026-12-18 12:00 UTC" in result.stdout
    assert "Stale after the rebase." in result.stdout
    assert "review-comment" not in result.stderr


def test_review_view_json_has_gh_review_fields(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/reviews/rv_1", json=code_review())
    fields = "author,body,commit,id,state,submittedAt"

    result = code_env.invoke(
        "pr", "review", "view", "7", "rv_1", "-R", "acme/widget", "--json", fields
    )

    assert result.exit_code == 0, result.output
    item = validate_output(result.stdout, "pull-request-review")
    assert item["state"] == "APPROVED"
    assert item["author"]["login"] == "bob"
    assert item["commit"] == {"oid": COMMIT}


def test_review_view_with_one_value_takes_the_current_branchs_pull_request(
    code_env: CodeEnv,
) -> None:
    code_env.checkout({"origin": ORIGIN})
    code_env.git("checkout", "-q", "-b", "feature", cwd=Path.cwd())
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "GET",
        PULLS,
        params={"head": "feature", "state": "open", "limit": 1},
        json=page([pull_summary()]),
    )
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/reviews/rv_9", json=code_review("rv_9"))

    result = code_env.invoke("pr", "review", "view", "rv_9", "--json", "id")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"id": "rv_9"}


def test_pr_review_keeps_submitting_reviews(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "POST",
        f"{PULLS}/7/reviews",
        match_json={"event": "approve", "body": ""},
        json=code_review(),
    )

    result = code_env.invoke("pr", "review", "7", "--approve", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Approved pull request acme/widget#7" in result.stderr + result.stdout


def test_review_view_takes_at_most_two_values(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "review", "view", "7", "rv_1", "extra", "-R", "acme/widget")

    assert result.exit_code == 2
    assert "Pass [PR] REVIEW-ID" in result.stderr
    assert code_env.requests() == []


def test_review_view_help_names_the_command(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "review", "view", "--help")

    assert result.exit_code == 0
    assert "pr review view [OPTIONS] [PR] REVIEW-ID" in result.stdout


# ── pr review dismiss ────────────────────────────────────────────────────────


def test_review_dismiss_sends_the_message(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "PUT",
        f"{PULLS}/7/reviews/rv_1/dismissals",
        match_json={"message": "Stale after the rebase."},
        json=code_review(dismissed=True),
    )
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "PUT",
        f"{PULLS}/7/reviews/rv_1/dismissals",
        json=code_review(dismissed=True),
    )

    result = code_env.invoke(
        "pr", "review", "dismiss", "7", "rv_1", "-m", "Stale after the rebase.", "-R", "acme/widget"
    )
    as_json = code_env.invoke(
        "pr", "review", "dismiss", "7", "rv_1", "-m", "x", "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 0, result.output
    assert "Dismissed review rv_1 of acme/widget#7" in result.stderr + result.stdout
    assert json.loads(as_json.stdout)["state"] == "DISMISSED"


@pytest.mark.parametrize(
    ("status", "kind", "hint"),
    [
        (422, "ValidationFailed", "Only an approval or a change request can be dismissed."),
        (409, "Conflict", "The review is dismissed already."),
    ],
)
def test_review_dismiss_explains_refusals(
    code_env: CodeEnv, status: int, kind: str, hint: str
) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "PUT", f"{PULLS}/7/reviews/rv_1/dismissals", status=status, json=error(kind, "Refused")
    )

    result = code_env.invoke(
        "pr", "review", "dismiss", "7", "rv_1", "-m", "Why", "-R", "acme/widget"
    )

    assert result.exit_code == 1
    assert hint in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["7", "rv_1", "-m", "  "], "--message cannot be empty."),
        (["7", "rv_1", "-m", "x" * 501], "--message takes at most 500 characters."),
        (["7", "rv_1"], "Missing option"),
    ],
)
def test_review_dismiss_usage_errors_send_nothing(
    code_env: CodeEnv, args: list[str], message: str
) -> None:
    result = code_env.invoke("pr", "review", "dismiss", *args, "-R", "acme/widget")

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests() == []


def test_reviews_and_line_comments_need_the_review_comments_feature(code_env: CodeEnv) -> None:
    _without("review_comments", code_env)

    for args in (
        ["pr", "review", "view", "7", "rv_1"],
        ["pr", "review", "dismiss", "7", "rv_1", "-m", "Why"],
        ["pr", "review-comment", "list", "7"],
        ["pr", "review-comment", "view", "rc_1"],
        ["pr", "review-comment", "reply", "rc_1", "-b", "Done"],
    ):
        result = code_env.invoke(*args, "-R", "acme/widget")
        assert result.exit_code == 1, args
        assert "review_comments" in result.stderr or "review comments" in result.stderr, args
    assert code_env.requests() == []


# ── pr review-comment list ───────────────────────────────────────────────────


def test_comment_list_of_a_pull_request(code_env: CodeEnv, terminal) -> None:
    _repository(code_env)
    add_pull(code_env)
    items = [
        line_comment(),
        line_comment("rc_2", start_line=10, resolved=True, outdated=True, review_id=None),
        line_comment("rc_3", deleted=True, body=None),
    ]
    code_env.add("GET", f"{PULLS}/7/review-comments", params={"limit": 30}, json=page(items))

    result = code_env.invoke("pr", "review-comment", "list", "7", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "Showing 3 line comments on acme/widget#7" in text
    assert "src/app.py:12" in text
    assert "src/app.py:10-12" in text
    assert "Rename this." in text
    assert "It reads oddly." not in text
    assert "resolved, outdated" in text
    assert "(deleted)" in text
    assert "PULL REQUEST" not in text


def test_comment_list_cuts_nothing_for_a_script(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    items = [line_comment(body="word " * 20 + "end.\n\nSecond\tline."), line_comment("rc_2")]
    code_env.add("GET", f"{PULLS}/7/review-comments", params={"limit": 30}, json=page(items))

    result = code_env.invoke("pr", "review-comment", "list", "7", "-R", "acme/widget")

    first, second = result.stdout.splitlines()
    assert first.split("\t")[3] == "word " * 20 + "end. Second line."
    assert second.split("\t")[0] == "rc_2"


def test_comment_list_all_pages_through_the_repository(code_env: CodeEnv, terminal) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{REPO_PATH}/review-comments",
        params={"limit": 2},
        json=page([line_comment()], next_cursor="c2"),
    )
    code_env.add(
        "GET",
        f"{REPO_PATH}/review-comments",
        params={"limit": 1, "cursor": "c2"},
        json=page([line_comment("rc_2", pull_request_number=9)]),
    )

    result = code_env.invoke(
        "pr", "review-comment", "list", "--all", "-L", "2", "-R", "acme/widget"
    )

    assert result.exit_code == 0, result.output
    assert "Showing 2 line comments in acme/widget" in result.stdout
    assert "PULL REQUEST" in result.stdout
    assert "#9" in result.stdout


def test_comment_list_json_and_jq(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "GET",
        f"{PULLS}/7/review-comments",
        params={"limit": 30},
        json=page([line_comment(side="base"), line_comment("rc_2", side="other")]),
    )
    _repository(code_env)
    add_pull(code_env)
    code_env.add(
        "GET", f"{PULLS}/7/review-comments", params={"limit": 30}, json=page([line_comment()])
    )
    every = ",".join(
        [
            "author", "body", "commit", "createdAt", "diffSide", "id", "isDeleted", "isOutdated",
            "isResolved", "lastEditedAt", "line", "originalCommit", "originalLine",
            "originalStartLine", "path", "pullRequestNumber", "reviewId", "startLine", "threadId",
        ]
    )  # fmt: skip

    result = code_env.invoke(
        "pr", "review-comment", "list", "7", "-R", "acme/widget", "--json", every
    )
    jq = code_env.invoke(
        "pr",
        "review-comment",
        "list",
        "7",
        "-R",
        "acme/widget",
        "--json",
        "id,path",
        "-q",
        ".[].path",
    )

    assert result.exit_code == 0, result.output
    first, second = validate_output(result.stdout, "pull-request-review-comment", array=True)
    assert first["diffSide"] == "LEFT"
    assert second["diffSide"] == "OTHER"
    assert first["originalCommit"] == {"oid": ORIGINAL}
    assert first["author"]["login"] == "carol"
    assert jq.stdout == "src/app.py\n"


def test_comment_list_empty_and_conflicting_arguments(code_env: CodeEnv) -> None:
    _repository(code_env)
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/review-comments", params={"limit": 30}, json=page([]))

    empty = code_env.invoke("pr", "review-comment", "list", "7", "-R", "acme/widget")
    both = code_env.invoke("pr", "review-comment", "list", "7", "--all", "-R", "acme/widget")

    assert "No line comments found on acme/widget#7." in empty.stderr
    assert both.exit_code == 2
    assert "Pass either a pull request or --all, not both." in both.stderr


# ── pr review-comment view ───────────────────────────────────────────────────


def test_comment_view_prints_the_comment(code_env: CodeEnv) -> None:
    _repository(code_env)
    comment = line_comment(
        outdated=True,
        resolved=True,
        original_start_line=8,
        edited_at="2026-12-18T12:00:00Z",
        review_id=None,
        side="base",
    )
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=comment)

    result = code_env.invoke("pr", "review-comment", "view", "rc_1", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "carol commented on src/app.py:12 in acme/widget#7 • 2026-12-18 11:00 UTC" in text
    assert "th_1" in text
    assert "none (a reply posted on its own)" in text
    assert "resolved, outdated" in text
    assert "line 8-10 at dddddddddddd" in text
    assert "base" in text
    assert "  Rename this." in text


def test_comment_view_json(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())

    result = code_env.invoke(
        "pr",
        "review-comment",
        "view",
        "rc_1",
        "-R",
        "acme/widget",
        "--json",
        "id,threadId,diffSide",
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"diffSide": "RIGHT", "id": "rc_1", "threadId": "th_1"}


def test_comment_view_not_found(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET", f"{REPO_PATH}/review-comments/rc_x", status=404, json=error("NotFound", "No comment")
    )

    result = code_env.invoke("pr", "review-comment", "view", "rc_x", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "No comment" in result.stderr


# ── pr review-comment reply ──────────────────────────────────────────────────


def test_comment_reply_posts_in_the_thread(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())
    code_env.add(
        "POST",
        f"{PULLS}/7/review-comments/rc_1/replies",
        match_json={"body": "Done."},
        status=201,
        json=line_comment("rc_5", body="Done.", review_id=None, mentions_not_notified=["eve"]),
    )

    result = code_env.invoke(
        "pr", "review-comment", "reply", "rc_1", "-b", "Done.", "-R", "acme/widget"
    )

    assert result.exit_code == 0, result.output
    assert "Replied to rc_1 on src/app.py:12 in acme/widget#7" in result.stderr + result.stdout
    assert "@eve" in result.stderr


def test_comment_reply_from_a_file_with_root_json(code_env: CodeEnv, tmp_path: Path) -> None:
    body = tmp_path / "reply.md"
    body.write_text("From a file.\n", encoding="utf-8")
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())
    code_env.add(
        "POST",
        f"{PULLS}/7/review-comments/rc_1/replies",
        match_json={"body": "From a file.\n"},
        status=201,
        json=line_comment("rc_6", body="From a file.\n"),
    )

    result = code_env.invoke(
        "pr",
        "review-comment",
        "reply",
        "rc_1",
        "-F",
        str(body),
        "-R",
        "acme/widget",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == "rc_6"


def test_comment_reply_in_a_locked_conversation(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())
    code_env.add(
        "POST",
        f"{PULLS}/7/review-comments/rc_1/replies",
        status=403,
        json=error("ConversationLocked", "The conversation is locked."),
    )
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())
    code_env.add(
        "POST",
        f"{PULLS}/7/review-comments/rc_1/replies",
        status=403,
        json=error("Forbidden", "No."),
    )

    locked = code_env.invoke(
        "pr", "review-comment", "reply", "rc_1", "-b", "x", "-R", "acme/widget"
    )
    forbidden = code_env.invoke(
        "pr", "review-comment", "reply", "rc_1", "-b", "x", "-R", "acme/widget"
    )

    assert locked.exit_code == 1
    assert "triage access" in locked.stderr
    assert forbidden.exit_code == 1
    assert "triage access" not in forbidden.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Without a terminal, pass --body or --body-file."),
        (["-b", "x", "-F", "y"], "Pass either --body or --body-file, not both."),
    ],
)
def test_comment_reply_usage_errors_send_nothing(
    code_env: CodeEnv, args: list[str], message: str
) -> None:
    result = code_env.invoke("pr", "review-comment", "reply", "rc_1", *args, "-R", "acme/widget")

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests() == []


def test_comment_reply_refuses_an_empty_or_long_body(code_env: CodeEnv) -> None:
    for body in ("   ", "x" * 65537):
        _repository(code_env)
        code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())

        result = code_env.invoke(
            "pr", "review-comment", "reply", "rc_1", "-b", body, "-R", "acme/widget"
        )

        assert result.exit_code == 2
    assert code_env.requests("POST", f"{PULLS}/7/review-comments/rc_1/replies") == []


def test_comment_reply_in_a_terminal_opens_the_editor(code_env: CodeEnv, monkeypatch) -> None:
    from rvs.code import gitlocal

    code_env.interactive()
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, filename: "Written.\n")
    _repository(code_env)
    code_env.add("GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment())
    code_env.add(
        "POST",
        f"{PULLS}/7/review-comments/rc_1/replies",
        match_json={"body": "Written.\n"},
        status=201,
        json=line_comment("rc_7"),
    )

    result = code_env.invoke("pr", "review-comment", "reply", "rc_1", "-R", "acme/widget")

    assert result.exit_code == 0, result.output


def test_comment_reply_needs_the_pull_request_number(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET", f"{REPO_PATH}/review-comments/rc_1", json=line_comment(pull_request_number=None)
    )

    result = code_env.invoke(
        "pr", "review-comment", "reply", "rc_1", "-b", "x", "-R", "acme/widget"
    )

    assert result.exit_code == 1
    assert "did not say which pull request" in result.stderr


def test_review_comment_mapping_of_a_sparse_object() -> None:
    from rvs.code.pr_reviews import location, review_comment

    mapped = review_comment({})
    assert mapped["author"] is None
    assert mapped["diffSide"] is None
    assert mapped["isDeleted"] is False
    assert location({"path": "a", "line": 3, "start_line": 3}) == "a:3"
