"""`rvs code issue`: gh's verbs, flags, prompts, and JSON fields over the Code issue routes."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from code_support import (
    CODE_META,
    REPO_REF,
    WEB_HOST,
    CodeEnv,
    error,
    git_repository,
    page,
    validate_output,
)
from rvs.code import browse, discussion, gitlocal
from rvs.code import issue as issue_mod


BASE = f"/v0/code/repositories/{REPO_REF}"
WEB = f"{WEB_HOST}/code/in/acme/widget"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fixed_now(monkeypatch) -> None:
    monkeypatch.setattr(discussion, "_now", lambda: NOW)


def person(handle: str | None = "alice", principal: str = "pr-alice") -> dict[str, Any]:
    return {"principal_id": principal, "handle": handle, "display_label": "Alice"}


def label(name: str = "bug", color: str = "d73a4a") -> dict[str, Any]:
    return {
        "id": f"lb_{name}",
        "name": name,
        "color": color,
        "description": f"{name} things",
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
    }


def summary(number: int = 12, **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "number": number,
        "title": f"Issue {number}",
        "state": "open",
        "state_reason": None,
        "author": person(),
        "assignees": [person("bob", "pr-bob")],
        "labels": [label()],
        "milestone": {"number": 1, "title": "v1", "state": "open", "due_on": None},
        "comments_count": 0,
        "locked": False,
        "hidden": False,
        "html_url": f"{WEB}/issues/{number}",
        "created_at": "2026-12-15T12:00:00Z",
        "updated_at": "2026-12-16T12:00:00Z",
        "closed_at": None,
    }
    item.update(overrides)
    return item


def detail(number: int = 12, **overrides: Any) -> dict[str, Any]:
    item = summary(number)
    item.update(
        {
            "body": "It breaks.",
            "body_html": "<p>It breaks.</p>",
            "html_url": f"{WEB}/issues/{number}",
            "closed_by": None,
            "lock": None,
            "mentions_not_notified": [],
            "revision": 3,
            "template_skipped_assignees": [],
            "template_skipped_labels": [],
            "viewer": {
                "can_close": True,
                "can_comment": True,
                "can_edit": True,
                "can_triage": True,
            },
        }
    )
    item.update(overrides)
    return item


def comment(
    comment_id: str = "c1", author: dict[str, Any] | None = None, **overrides: Any
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": comment_id,
        "author": author or person(),
        "body": f"comment {comment_id}",
        "body_html": "",
        "created_at": "2026-12-16T11:00:00Z",
        "edited_at": None,
        "deleted": False,
        "deleted_at": None,
        "hidden": False,
        "mentions_not_notified": [],
    }
    item.update(overrides)
    return item


def me(env: CodeEnv, handle: str | None = "alice") -> None:
    env.add(
        "GET",
        "/v0/platform/me",
        json={"user": {"handle": handle, "display_name": None} if handle else None},
    )


def people(env: CodeEnv, handle: str, principal: str) -> None:
    env.add(
        "GET",
        f"{BASE}/people",
        params={"q": handle, "limit": 100},
        json=page([person(f"{handle}x", "pr-other"), person(handle, principal)]),
    )


def milestones(env: CodeEnv) -> None:
    items = [
        {"number": 1, "title": "v1", "state": "open"},
        {"number": 7, "title": "Later", "state": "closed"},
    ]
    env.add(
        "GET",
        f"{BASE}/milestones",
        params={"state": "all", "limit": 100},
        json={**page(items), "open_count": 1, "closed_count": 1},
    )


def resolved(env: CodeEnv) -> None:
    env.resolve("acme/widget", repository=git_repository())


# ── create ───────────────────────────────────────────────────────────────────


def test_create_sends_every_flag_and_prints_the_url(code_env: CodeEnv) -> None:
    resolved(code_env)
    me(code_env)
    people(code_env, "alice", "pr-alice")
    people(code_env, "bob", "pr-bob")
    milestones(code_env)
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={
            "title": "Crash",
            "body": "Steps",
            "labels": ["bug", "ui"],
            "assignees": ["pr-alice", "pr-bob"],
            "milestone": 7,
        },
        json=detail(13, mentions_not_notified=["carol"]),
    )

    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "Crash", "-b", "Steps",
        "-l", "bug,ui", "-l", "bug", "-a", "@me", "-a", "bob", "-m", "later",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/issues/13"
    assert "@carol" in result.stderr


def test_create_reads_the_body_from_stdin_and_alias_new_works(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={"title": "T", "body": "from stdin\n"},
        json=detail(),
    )

    result = code_env.invoke(
        "issue", "new", "-R", "acme/widget", "-t", "T", "-F", "-", input="from stdin\n"
    )

    assert result.exit_code == 0, result.stderr


def test_create_without_a_terminal_needs_title_and_body(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke("issue", "create", "-R", "acme/widget", "-t", "T", root_json=True)

    assert result.exit_code == 2
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "UsageInvalid"
    assert "--title and --body" in envelope["message"]


def test_create_refuses_body_and_body_file_together(code_env: CodeEnv, tmp_path) -> None:
    body_file = tmp_path / "body.md"
    body_file.write_text("x", encoding="utf-8")

    result = code_env.invoke("issue", "create", "-t", "T", "-b", "x", "-F", str(body_file))

    assert result.exit_code == 2
    assert "either --body or --body-file" in result.stderr


def test_create_reports_an_unreadable_body_file(code_env: CodeEnv) -> None:
    result = code_env.invoke("issue", "create", "-t", "T", "-F", "missing.md")

    assert result.exit_code == 2
    assert "Could not read the body file missing.md" in result.stderr


TEMPLATES = {
    "blank_issues_enabled": True,
    "commit_sha": "abc",
    "contact_links": [],
    "errors": [],
    "source": ".github/ISSUE_TEMPLATE",
    "templates": [
        {
            "name": "Bug report",
            "file_name": "bug.md",
            "kind": "markdown",
            "about": "Something broke",
            "title": "[bug] ",
            "body": "## Steps\n",
            "labels": ["bug"],
            "assignees": [],
            "fields": [],
            "legacy": False,
            "path": ".github/ISSUE_TEMPLATE/bug.md",
        },
        {
            "name": "Survey",
            "file_name": "survey.yml",
            "kind": "form",
            "about": "",
            "title": "",
            "body": "",
            "labels": [],
            "assignees": [],
            "fields": [],
            "legacy": False,
            "path": ".github/ISSUE_TEMPLATE/survey.yml",
        },
    ],
}


def test_create_in_a_terminal_prompts_and_starts_from_a_template(
    code_env: CodeEnv, monkeypatch
) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)
    edited: list[str] = []

    def fake_edit(initial: str, **_: Any) -> str:
        edited.append(initial)
        return initial + "1. click\n"

    monkeypatch.setattr(issue_mod, "edit_text", fake_edit)
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={"title": "[bug] crash", "body": "## Steps\n1. click\n", "template": "bug.md"},
        json=detail(template_skipped_labels=["triage"]),
    )

    result = code_env.invoke("issue", "create", "-R", "acme/widget", input="1\n[bug] crash\n")

    assert result.exit_code == 0, result.stderr
    assert edited == ["## Steps\n"]
    assert "Bug report - Something broke" in result.stderr
    assert "3. Open a blank issue" in result.stderr
    assert "labels were left out: triage" in result.stderr


def test_create_in_a_terminal_with_a_blank_issue(code_env: CodeEnv, monkeypatch) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)
    monkeypatch.setattr(issue_mod, "edit_text", lambda initial, **_: "text")
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={"title": "Q", "body": "text"},
        json=detail(),
    )

    result = code_env.invoke("issue", "create", "-R", "acme/widget", input="3\nQ\n")

    assert result.exit_code == 0, result.stderr


def test_create_in_a_terminal_uses_a_legacy_template_and_refuses_a_bad_choice(
    code_env: CodeEnv, monkeypatch
) -> None:
    legacy = {**TEMPLATES["templates"][0], "legacy": True, "title": ""}
    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issue-templates", json={**TEMPLATES, "templates": [legacy]})
    monkeypatch.setattr(issue_mod, "edit_text", lambda initial, **_: initial)
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={"title": "Q", "body": "## Steps\n", "template": "bug.md"},
        json=detail(),
    )

    assert code_env.invoke("issue", "create", "-R", "acme/widget", input="Q\n").exit_code == 0

    resolved(code_env)
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)
    refused = code_env.invoke("issue", "create", "-R", "acme/widget", input="9\n")
    assert refused.exit_code == 2
    assert "from 1 to 3" in refused.stderr


def test_create_in_a_terminal_refuses_an_issue_form(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)

    result = code_env.invoke("issue", "create", "-R", "acme/widget", "-T", "survey")

    assert result.exit_code == 1
    assert "issue form" in result.stderr
    assert "--web" in result.stderr


def test_create_with_a_template_flag_and_root_json(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)
    code_env.add(
        "POST",
        f"{BASE}/issues",
        status=201,
        match_json={"title": "T", "body": "B", "template": "bug.md"},
        json=detail(),
    )

    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-T", "Bug Report",
        root_json=True,
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "issue")
    assert data["number"] == 12
    assert data["url"] == f"{WEB}/issues/12"


def test_create_refuses_an_unknown_template(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)

    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-T", "x"
    )

    assert result.exit_code == 2
    assert "Bug report, Survey" in result.stderr


def test_create_web_prints_the_new_issue_page(code_env: CodeEnv, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(browse, "_open_url", lambda url: opened.append(url) or True)
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issue-templates", json=TEMPLATES)

    result = code_env.invoke("issue", "create", "-R", "acme/widget", "--web", "-T", "bug.md")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/issues/new?template=bug.md"
    assert opened == []

    code_env.interactive()
    resolved(code_env)
    assert code_env.invoke("issue", "create", "-R", "acme/widget", "-w").exit_code == 0
    assert opened == [f"{WEB}/issues/new"]


def test_create_web_takes_no_title(code_env: CodeEnv) -> None:
    result = code_env.invoke("issue", "create", "--web", "-t", "T")

    assert result.exit_code == 2
    assert "takes no title" in result.stderr


def test_create_refuses_an_empty_title_and_unknown_people(code_env: CodeEnv, monkeypatch) -> None:
    resolved(code_env)
    code_env.interactive()
    monkeypatch.setattr(issue_mod, "edit_text", lambda initial, **_: "x")
    assert (
        code_env.invoke("issue", "create", "-R", "acme/widget", "-t", " ", "-b", "x").exit_code == 2
    )

    resolved(code_env)
    code_env.add("GET", f"{BASE}/people", params={"q": "nobody", "limit": 100}, json=page([]))
    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-a", "@nobody"
    )
    assert result.exit_code == 1
    assert "No one with the handle nobody can read acme/widget" in result.stderr


def test_create_refuses_an_unknown_milestone_and_me_without_a_person(code_env: CodeEnv) -> None:
    resolved(code_env)
    milestones(code_env)
    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-m", "v9", root_json=True
    )
    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "NotFound"

    resolved(code_env)
    me(code_env, None)
    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-a", "@me"
    )
    assert result.exit_code == 1
    assert "@me names a person" in result.stderr


def test_milestones_need_the_server_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories", "issues"]})
    resolved(code_env)

    result = code_env.invoke(
        "issue", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-m", "v1", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


def test_issue_commands_need_the_issues_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("issue", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_prints_gh_style_rows(code_env: CodeEnv, terminal) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "open", "limit": 30},
        json=page([summary(12), summary(9, labels=[])]),
    )

    result = code_env.invoke("issue", "ls", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert "Showing 2 open issues in acme/widget" in result.stdout
    assert "#12" in result.stdout and "Issue 12" in result.stdout and "bug" in result.stdout
    assert "about 1 day ago" in result.stdout


def test_list_sends_the_filters(code_env: CodeEnv) -> None:
    resolved(code_env)
    me(code_env)
    people(code_env, "alice", "pr-alice")
    people(code_env, "bob", "pr-bob")
    people(code_env, "carol", "pr-carol")
    milestones(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={
            "state": "closed",
            "labels": "bug,ui",
            "assignee": "pr-alice",
            "author": "pr-bob",
            "mention": "pr-carol",
            "milestone": "7",
            "limit": 5,
        },
        json=page([summary(3, state="closed")]),
    )

    result = code_env.invoke(
        "issue", "list", "-R", "acme/widget", "-s", "closed", "-l", "bug", "-l", "ui",
        "-a", "@me", "-A", "bob", "--mention", "carol", "-m", "7", "-L", "5",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert result.stdout == "3\tCLOSED\tIssue 3\tbug\t2026-12-16T12:00:00Z\n"


def test_list_without_milestone_and_by_milestone(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "all", "milestone": "none", "limit": 30},
        json=page([]),
    )
    result = code_env.invoke("issue", "list", "-R", "acme/widget", "-s", "all", "--no-milestone")
    assert result.exit_code == 0, result.stderr
    assert "No issues match your search in acme/widget." in result.stderr

    # A title or a number; the server takes the number, also of a closed milestone.
    for given, number in (("V1", "1"), ("later", "7"), ("7", "7")):
        resolved(code_env)
        milestones(code_env)
        code_env.add(
            "GET",
            f"{BASE}/issues",
            params={"state": "open", "milestone": number, "limit": 30},
            json=page([]),
        )
        assert code_env.invoke("issue", "list", "-R", "acme/widget", "-m", given).exit_code == 0


@pytest.mark.parametrize("given", ["v9", "9", "none"])
def test_list_by_a_milestone_that_does_not_exist_says_so(code_env: CodeEnv, given: str) -> None:
    resolved(code_env)
    milestones(code_env)

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "-m", given)

    assert result.exit_code == 1
    assert f'No milestone "{given}" in acme/widget.' in result.stderr
    assert "by its title or its number" in result.stderr


def test_a_milestone_is_found_on_a_later_page(code_env: CodeEnv) -> None:
    resolved(code_env)
    first = page([{"number": 1, "title": "v1", "state": "open"}], next_cursor="next")
    path = f"{BASE}/milestones"
    code_env.add("GET", path, params={"state": "all", "limit": 100}, json=first)
    code_env.add(
        "GET",
        path,
        params={"state": "all", "limit": 100, "cursor": "next"},
        json=page([{"number": 120, "title": "Winter", "state": "closed"}]),
    )
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "open", "milestone": "120", "limit": 30},
        json=page([]),
    )

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "-m", "winter")

    assert result.exit_code == 0, result.stderr


def test_list_with_no_issues_says_so(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues", params={"state": "open", "limit": 30}, json=page([]))

    result = code_env.invoke("issue", "list", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "No open issues in acme/widget." in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["-s", "merged"], 'Invalid value "merged" for --state: use open, closed, or all.'),
        (["-m", "v1", "--no-milestone"], "either --milestone or --no-milestone"),
        (["--web", "-l", "bug"], "without filters"),
        (["--json", "isPinned"], 'Unknown JSON field: "isPinned"'),
    ],
)
def test_list_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("issue", "list", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_list_bare_json_lists_the_fields(code_env: CodeEnv) -> None:
    result = code_env.invoke("issue", "list", "--json")

    assert result.exit_code == 2
    for name in ("assignees", "comments", "reactionGroups", "stateReason", "url"):
        assert f"  {name}" in result.stderr


def test_list_json_takes_urls_from_the_listing_without_reading_each_issue(
    code_env: CodeEnv,
) -> None:
    resolved(code_env)
    sent = "https://code.example.test/acme/widget/issues/12"
    # An older server may leave a listing's address out: it is the Git repository's issues/<n>.
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "open", "limit": 30},
        json=page([summary(12, html_url=sent), summary(9, html_url=None)]),
    )

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "--json", "number,url,labels")

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "issue", array=True, partial=True)
    labels = [{"color": "d73a4a", "description": "bug things", "id": "lb_bug", "name": "bug"}]
    assert data == [
        {"number": 12, "url": sent, "labels": labels},
        {"number": 9, "url": f"{WEB}/issues/9", "labels": labels},
    ]


def test_list_json_url_is_null_without_any_web_address(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(html_url=None))
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "open", "limit": 30},
        json=page([summary(12, html_url=None)]),
    )

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "--json", "number,url")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == [{"number": 12, "url": None}]


def test_list_root_json_completes_body_comments_and_reactions(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues",
        params={"state": "open", "limit": 30},
        json=page([summary(12, comments_count=2), summary(9)]),
    )
    code_env.add("GET", f"{BASE}/issues/12", json=detail(12, comments_count=2))
    code_env.add(
        "GET", f"{BASE}/issues/9", json=detail(9, state="closed", state_reason="completed")
    )
    code_env.add(
        "GET",
        f"{BASE}/issues/12/comments",
        params={"limit": 100},
        json=page([comment("c1", edited_at="2026-12-16T12:00:00Z"), comment("c2", deleted=True)]),
    )
    summary_body = {
        "number": 12,
        "thread_subject_id": "t12",
        "items": [
            {
                "subject_type": "comment",
                "subject_id": "c1",
                "groups": [{"content": "heart", "count": 5}],
            },
            {
                "subject_type": "thread",
                "subject_id": "t12",
                "groups": [{"content": "+1", "count": 2}, {"content": "party", "count": 1}],
            },
        ],
    }
    code_env.add("GET", f"{BASE}/threads/12/reaction-summary", json=summary_body)
    code_env.add("GET", f"{BASE}/threads/9/reaction-summary", json={"items": []})

    result = code_env.invoke("issue", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 0, result.stderr
    first, second = validate_output(result.stdout, "issue", array=True)
    assert first["body"] == "It breaks."
    assert first["comments"] == [
        {
            "author": {
                "handle": "alice",
                "id": "pr-alice",
                "is_bot": False,
                "login": "alice",
                "name": "Alice",
            },
            "body": "comment c1",
            "createdAt": "2026-12-16T11:00:00Z",
            "id": "c1",
            "includesCreatedEdit": True,
            "isMinimized": False,
        }
    ]
    assert first["reactionGroups"] == [
        {"content": "THUMBS_UP", "users": {"totalCount": 2}},
        {"content": "PARTY", "users": {"totalCount": 1}},
    ]
    assert first["assignees"] == [
        {"handle": "bob", "id": "pr-bob", "login": "bob", "name": "Alice"}
    ]
    assert first["milestone"] == {"dueOn": None, "number": 1, "state": "OPEN", "title": "v1"}
    assert first["state"] == "OPEN" and first["stateReason"] == "" and first["closed"] is False
    assert second["comments"] == [] and second["reactionGroups"] == []
    assert second["state"] == "CLOSED" and second["stateReason"] == "COMPLETED"


def test_list_web_opens_the_issues_page(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "--web")

    assert result.exit_code == 0
    assert result.stdout.strip() == f"{WEB}/issues"


def test_web_view_without_an_address_fails(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(html_url=None))

    result = code_env.invoke("issue", "list", "-R", "acme/widget", "--web", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "InvalidResponse"


# ── view ─────────────────────────────────────────────────────────────────────


def test_view_prints_the_issue(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues/12",
        json=detail(
            comments_count=1,
            locked=True,
            lock={"reason": "too_heated", "locked_at": "2026-12-16T00:00:00Z", "locked_by": None},
        ),
    )

    result = code_env.invoke("issue", "view", "12", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "Issue 12 #12"
    assert lines[1] == "Open • alice opened about 2 days ago • 1 comment"
    assert "Assignees: bob" in lines
    assert "Labels: bug" in lines
    assert "Milestone: v1" in lines
    assert "Locked: too heated" in lines
    assert "It breaks." in lines
    assert f"View this issue on Ravenstash: {WEB}/issues/12" in lines


def test_view_with_comments_and_a_not_planned_issue(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues/12",
        json=detail(
            comments_count=2,
            state="closed",
            state_reason="not_planned",
            body="",
            html_url=None,
            labels=[],
            assignees=[],
            milestone=None,
        ),
    )
    code_env.add(
        "GET",
        f"{BASE}/issues/12/comments",
        params={"limit": 100},
        json=page(
            [
                comment("c1", author=person("bob", "pr-bob"), edited_at="2026-12-16T12:00:00Z"),
                comment("c2", deleted=True),
                comment("c3", body=None, hidden=True),
            ]
        ),
    )

    result = code_env.invoke("issue", "view", "#12", "-R", "acme/widget", "--comments")

    assert result.exit_code == 0, result.stderr
    assert "Closed as not planned • alice opened" in result.stdout
    assert "No description provided." in result.stdout
    assert "bob • about 1 day ago • Edited" in result.stdout
    assert "comment c1" in result.stdout
    assert "comment c2" not in result.stdout
    assert "(hidden)" in result.stdout
    assert "Labels:" not in result.stdout
    assert "View this issue" not in result.stdout


def test_view_json_reads_comments_when_asked(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(comments_count=1))
    code_env.add("GET", f"{BASE}/issues/12/comments", params={"limit": 100}, json=page([comment()]))

    result = code_env.invoke(
        "issue", "view", "12", "-R", "acme/widget", "--json", "title,comments,author,body"
    )

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "issue", partial=True)
    assert list(data) == ["title", "comments", "author", "body"]
    assert data["comments"][0]["id"] == "c1"


@pytest.mark.parametrize("words", [["--comments"], ["--json", "comments"]])
def test_view_shows_every_comment(code_env: CodeEnv, words: list[str]) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(comments_count=120))
    path = f"{BASE}/issues/12/comments"
    comments = [comment(f"c{number}") for number in range(120)]
    code_env.add("GET", path, params={"limit": 100}, json=page(comments[:100], "second"))
    code_env.add("GET", path, params={"cursor": "second", "limit": 100}, json=page(comments[100:]))

    result = code_env.invoke("issue", "view", "12", "-R", "acme/widget", *words)

    assert result.exit_code == 0, result.stderr
    assert "comment c119" in result.stdout


def test_view_takes_the_issue_url(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(), params={"realm": "internal"})
    code_env.add("GET", f"{BASE}/issues/12", json=detail())

    result = code_env.invoke("issue", "view", f"{WEB}/issues/12", "--json", "number")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {"number": 12}


def test_view_takes_a_global_issue_url(code_env: CodeEnv) -> None:
    repository = git_repository(realm="global")
    code_env.resolve("acme/widget", repository=repository, params={"realm": "global"})
    code_env.add("GET", f"{BASE}/issues/4", json=detail(4))

    result = code_env.invoke(
        "issue", "view", f"{WEB_HOST}/code/acme/widget/issues/4/", "--json", "number"
    )

    assert result.exit_code == 0, result.stderr


def test_view_refuses_a_url_of_another_git_repository(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke(
        "issue", "view", "https://github.com/acme/widget/issues/12", "-R", "acme/widget"
    )

    assert result.exit_code == 2
    assert "is not an issue of acme/widget" in result.stderr


@pytest.mark.parametrize(
    "value", ["0", "twelve", f"{WEB}/pull/12", "https://example.test/issues/1"]
)
def test_view_refuses_what_is_no_issue_reference(code_env: CodeEnv, value: str) -> None:
    result = code_env.invoke("issue", "view", value)

    assert result.exit_code == 2


def test_view_of_a_missing_issue_names_pull_requests(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET", f"{BASE}/issues/5", status=404, json=error("IssueNotFound", "Issue not found")
    )

    result = code_env.invoke("issue", "view", "5", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["message"] == "Issue #5 was not found in acme/widget."
    assert "rvs code pr" in envelope["hint"]


def test_view_web_opens_the_issue(code_env: CodeEnv, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(browse, "_open_url", lambda url: opened.append(url) or True)
    code_env.interactive()
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())

    result = code_env.invoke("issue", "view", "12", "-R", "acme/widget", "--web")

    assert result.exit_code == 0
    assert opened == [f"{WEB}/issues/12"]
    assert result.stdout.strip() == f"{WEB}/issues/12"


def test_view_from_the_checkout_remote(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": "https://git.rvsta.sh/acme/widget.git"})
    code_env.resolve("acme/widget", repository=git_repository(), params={"realm": "internal"})
    code_env.add("GET", f"{BASE}/issues/12", json=detail())

    result = code_env.invoke("issue", "view", "12", "--json", "title")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {"title": "Issue 12"}


# ── comment ──────────────────────────────────────────────────────────────────


def test_comment_with_a_body(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add(
        "POST",
        f"{BASE}/issues/12/comments",
        status=201,
        match_json={"body": "Thanks"},
        json=comment(),
    )

    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "-b", "Thanks")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/issues/12"


def test_comment_root_json_prints_the_comment(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add("POST", f"{BASE}/issues/12/comments", status=201, json=comment())

    result = code_env.invoke(
        "issue", "comment", "12", "-R", "acme/widget", "-b", "x", root_json=True
    )

    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "comment")["id"] == "c1"


def test_comment_edit_last_changes_your_own_last_comment(code_env: CodeEnv, monkeypatch) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    me(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues/12/comments",
        params={"limit": 100},
        json=page(
            [
                comment("c1"),
                comment("c2", body="old"),
                comment("c3", author=person("bob", "pr-bob")),
                comment("c4", deleted=True),
            ]
        ),
    )
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, **_: initial + " and new")
    code_env.add(
        "PATCH", f"{BASE}/comments/c2", match_json={"body": "old and new"}, json=comment("c2")
    )

    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "--edit-last")

    assert result.exit_code == 0, result.stderr


def test_comment_edit_last_without_an_own_comment(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    me(code_env)
    code_env.add(
        "GET",
        f"{BASE}/issues/12/comments",
        params={"limit": 100},
        json=page([comment(author=person("bob", "pr-bob"))]),
    )

    result = code_env.invoke(
        "issue", "comment", "12", "-R", "acme/widget", "--edit-last", "-b", "x", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "NotFound"
    assert envelope["message"] == "You have no comment on issue acme/widget#12."


def test_comment_delete_last_needs_confirmation(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    me(code_env)
    code_env.add("GET", f"{BASE}/issues/12/comments", params={"limit": 100}, json=page([comment()]))

    refused = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "--delete-last")

    assert refused.exit_code == 1
    assert "--yes" in refused.stderr

    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    me(code_env)
    code_env.add("GET", f"{BASE}/issues/12/comments", params={"limit": 100}, json=page([comment()]))
    code_env.add("DELETE", f"{BASE}/comments/c1", status=204)

    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "--delete-last", "-y")

    assert result.exit_code == 0, result.stderr
    assert "Deleted your last comment on issue acme/widget#12" in result.stdout


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["-b", "x", "--web"], "Pass either --body or --web, not both."),
        (["--edit-last", "--web"], "--edit-last cannot be combined with"),
    ],
)
def test_comment_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("issue", "comment", "12", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_comment_needs_a_body_without_a_terminal_and_refuses_an_empty_one(
    code_env: CodeEnv, monkeypatch
) -> None:
    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget")
    assert result.exit_code == 2
    assert "Without a terminal, pass --body or --body-file." in result.stderr
    assert not code_env.requests()

    resolved(code_env)
    code_env.interactive()
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, **_: "  \n")
    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "-e")
    assert result.exit_code == 2
    assert "The comment is empty" in result.stderr


def test_comment_web_opens_the_issue(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())

    result = code_env.invoke("issue", "comment", "12", "-R", "acme/widget", "--web")

    assert result.exit_code == 0
    assert result.stdout.strip() == f"{WEB}/issues/12"


def test_comment_on_a_locked_conversation_passes_the_refusal(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add(
        "POST",
        f"{BASE}/issues/12/comments",
        status=403,
        json=error("ConversationLocked", "The conversation is locked"),
    )

    result = code_env.invoke(
        "issue", "comment", "12", "-R", "acme/widget", "-b", "x", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "ConversationLocked"
    assert envelope["http_status"] == 403


# ── close / reopen ───────────────────────────────────────────────────────────


def test_close_with_a_comment_and_reason(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add(
        "POST", f"{BASE}/issues/12/comments", status=201, match_json={"body": "dup"}, json=comment()
    )
    code_env.add(
        "PATCH",
        f"{BASE}/issues/12",
        match_json={"state": "closed", "state_reason": "not_planned"},
        json=detail(state="closed"),
    )

    result = code_env.invoke(
        "issue", "close", "12", "-R", "acme/widget", "-c", "dup", "-r", "not planned"
    )

    assert result.exit_code == 0, result.stderr
    assert "Closed issue acme/widget#12 (Issue 12)" in result.stdout


def test_close_of_a_closed_issue_and_a_bad_reason(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(state="closed"))

    result = code_env.invoke("issue", "close", "12", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "is already closed" in result.stderr

    bad = code_env.invoke("issue", "close", "12", "-r", "wontfix")
    assert bad.exit_code == 2


def test_close_without_reason_and_reopen(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add("PATCH", f"{BASE}/issues/12", match_json={"state": "closed"}, json=detail())
    assert code_env.invoke("issue", "close", "12", "-R", "acme/widget").exit_code == 0

    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(state="closed"))
    code_env.add("POST", f"{BASE}/issues/12/comments", status=201, json=comment())
    code_env.add("PATCH", f"{BASE}/issues/12", match_json={"state": "open"}, json=detail())
    result = code_env.invoke("issue", "reopen", "12", "-R", "acme/widget", "-c", "again")
    assert result.exit_code == 0, result.stderr
    assert "Reopened issue acme/widget#12" in result.stdout

    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    result = code_env.invoke("issue", "reopen", "12", "-R", "acme/widget")
    assert result.exit_code == 0
    assert "is already open" in result.stderr


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_title_body_and_metadata(code_env: CodeEnv, tmp_path) -> None:
    body_file = tmp_path / "body.md"
    body_file.write_text("new body", encoding="utf-8")
    resolved(code_env)
    me(code_env)
    people(code_env, "alice", "pr-alice")
    people(code_env, "bob", "pr-bob")
    milestones(code_env)
    code_env.add(
        "PATCH",
        f"{BASE}/issues/12",
        match_json={"title": "New", "body": "new body"},
        json=detail(),
    )
    code_env.add(
        "PATCH",
        f"{BASE}/threads/12",
        match_json={
            "labels_add": ["ui"],
            "labels_remove": ["bug"],
            "assignees_add": ["pr-alice"],
            "assignees_remove": ["pr-bob"],
            "milestone": 1,
        },
        json={"number": 12, "kind": "issue", "labels": [], "assignees": [], "milestone": None},
    )

    result = code_env.invoke(
        "issue", "edit", "12", "-R", "acme/widget", "-t", "New", "-F", str(body_file),
        "--add-label", "ui", "--remove-label", "bug", "--add-assignee", "@me",
        "--remove-assignee", "bob", "-m", "V1",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/issues/12"


def test_edit_several_issues_and_remove_the_milestone(code_env: CodeEnv) -> None:
    resolved(code_env)
    for number in (12, 13):
        code_env.add("GET", f"{BASE}/issues/{number}", json=detail(number))
        code_env.add(
            "PATCH",
            f"{BASE}/threads/{number}",
            match_json={"milestone": None},
            json={"number": number, "kind": "issue", "labels": [], "assignees": []},
        )

    result = code_env.invoke(
        "issue", "edit", "12", f"{WEB}/issues/13", "-R", "acme/widget", "--remove-milestone"
    )

    assert result.exit_code == 0, result.stderr
    assert result.stdout.split() == [f"{WEB}/issues/12", f"{WEB}/issues/13"]


def test_edit_refuses_a_url_of_another_git_repository(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke(
        "issue", "edit", "12", f"{WEB_HOST}/code/in/acme/other/issues/2", "-R", "acme/widget",
        "--add-label", "x",
    )  # fmt: skip

    assert result.exit_code == 2


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Pass at least one change"),
        (["-m", "v1", "--remove-milestone"], "either --milestone or --remove-milestone"),
        (["13", "-t", "x"], "one issue at a time"),
    ],
)
def test_edit_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("issue", "edit", "12", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_edit_of_a_missing_issue(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("PATCH", f"{BASE}/issues/12", status=404, json=error("NotFound", "Not found"))

    result = code_env.invoke("issue", "edit", "12", "-R", "acme/widget", "-t", "x")

    assert result.exit_code == 1
    assert "Issue #12 was not found in acme/widget." in result.stderr


def test_edit_passes_a_revision_conflict(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "PATCH", f"{BASE}/issues/12", status=409, json=error("RevisionConflict", "Changed")
    )

    result = code_env.invoke("issue", "edit", "12", "-R", "acme/widget", "-t", "x", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "RevisionConflict"


# ── lock / unlock ────────────────────────────────────────────────────────────


def test_lock_with_a_reason(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add(
        "PUT",
        f"{BASE}/threads/12/lock",
        match_json={"reason": "resolved"},
        json={"locked_at": "2026-12-17T00:00:00Z", "locked_by": None, "reason": "resolved"},
    )

    result = code_env.invoke("issue", "lock", "12", "-R", "acme/widget", "-r", "resolved")

    assert result.exit_code == 0, result.stderr
    assert "Locked as RESOLVED: Issue acme/widget#12 (Issue 12)" in result.stdout


def test_lock_without_a_reason_sends_no_body(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    code_env.add(
        "PUT",
        f"{BASE}/threads/12/lock",
        json={"locked_at": "2026-12-17T00:00:00Z", "locked_by": None, "reason": None},
    )

    result = code_env.invoke("issue", "lock", "12", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert code_env.requests("PUT", f"{BASE}/threads/12/lock")[0].content == b""


def test_lock_of_a_locked_issue_and_bad_reason(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(locked=True, lock={"reason": "spam"}))

    result = code_env.invoke("issue", "lock", "12", "-R", "acme/widget", "-r", "spam")

    assert result.exit_code == 0
    assert "already locked" in result.stderr
    assert code_env.invoke("issue", "lock", "12", "-r", "angry").exit_code == 2


def test_unlock(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail(locked=True))
    code_env.add("DELETE", f"{BASE}/threads/12/lock", status=204)
    result = code_env.invoke("issue", "unlock", "12", "-R", "acme/widget")
    assert result.exit_code == 0, result.stderr
    assert "Unlocked: Issue acme/widget#12" in result.stdout

    resolved(code_env)
    code_env.add("GET", f"{BASE}/issues/12", json=detail())
    result = code_env.invoke("issue", "unlock", "12", "-R", "acme/widget")
    assert result.exit_code == 0
    assert "already unlocked" in result.stderr


# ── status ───────────────────────────────────────────────────────────────────


def _status_lists(env: CodeEnv, assigned: list[Any], mentioned: list[Any], mine: list[Any]) -> None:
    for param, items in (("assignee", assigned), ("mention", mentioned), ("author", mine)):
        env.add(
            "GET",
            f"{BASE}/issues",
            params={"state": "open", param: "pr-alice", "limit": 25},
            json=page(items),
        )


def test_status_shows_the_three_sections(code_env: CodeEnv) -> None:
    resolved(code_env)
    me(code_env)
    people(code_env, "alice", "pr-alice")
    _status_lists(code_env, [summary(12)], [], [summary(3, labels=[])])

    result = code_env.invoke("issue", "status", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    out = result.stdout
    assert "Relevant issues in acme/widget" in out
    assert "#12  Issue 12  (bug)  about 1 day ago" in out
    assert "There are no issues mentioning you" in out
    assert "#3  Issue 3  about 1 day ago" in out


def test_status_json_uses_gh_keys(code_env: CodeEnv) -> None:
    resolved(code_env)
    me(code_env)
    people(code_env, "alice", "pr-alice")
    _status_lists(code_env, [summary(12)], [summary(4)], [])

    result = code_env.invoke("issue", "status", "-R", "acme/widget", "--json", "number,url")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {
        "assigned": [{"number": 12, "url": f"{WEB}/issues/12"}],
        "mentioned": [{"number": 4, "url": f"{WEB}/issues/4"}],
        "createdBy": [],
    }


# ── helpers ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-17T11:59:30Z", "less than a minute ago"),
        ("2026-12-17T11:59:00Z", "about 1 minute ago"),
        ("2026-12-17T10:00:00Z", "about 2 hours ago"),
        ("2026-12-16T12:00:00", "about 1 day ago"),
        ("2026-10-01T12:00:00Z", "about 2 months ago"),
        ("2024-01-01T12:00:00Z", "about 2 years ago"),
        ("2027-01-01T00:00:00Z", "less than a minute ago"),
        ("yesterday", "yesterday"),
        (None, ""),
    ],
)
def test_fuzzy_ago_follows_gh(value: Any, expected: str) -> None:
    assert discussion.fuzzy_ago(value) == expected


def test_thread_references() -> None:
    assert discussion.parse_thread_ref("#7") == discussion.ThreadRef(7)
    ref = discussion.parse_thread_ref(f"{WEB}/issues/7#comment-1")
    assert ref.number == 7 and ref.web_prefix == WEB
    assert ref.url == f"{WEB}/issues/7"
    assert discussion.ThreadRef(3).url is None


def test_web_selector_refuses_a_short_path(code_env: CodeEnv) -> None:
    result = code_env.invoke("issue", "view", "https://example.test/x/issues/1")

    assert result.exit_code == 2
    assert "is not the web address of a Git repository" in result.stderr


def test_split_values_and_login() -> None:
    assert discussion.split_values(["a, b", "a", ""]) == ["a", "b"]
    assert discussion.split_values(None) == []
    assert (
        discussion.login({"handle": None, "display_label": "ci", "principal_id": "p"}) == "app/ci"
    )
    assert discussion.login({"handle": None, "display_label": None, "principal_id": "p"}) == "p"
    assert discussion.login(None) == "ghost"
