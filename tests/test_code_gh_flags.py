"""gh's flags in `rvs code`: those added for gh's scripts, and those refused with a reason."""

import io
import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from code_pr_support import PULLS, add_person, add_pull, code_person, pull_summary
from code_support import (
    INTERNAL_HOST,
    PERSONAL_REF,
    REPO_REF,
    WEB_HOST,
    error,
    git_repository,
    namespace,
    page,
    runner,
)
from rvs.code import diffs, gh_flags, gitlocal, pr_git, release_files


if TYPE_CHECKING:
    from pathlib import Path

    from code_support import CodeEnv


REPOS = "/v0/code/repositories"
DETAIL = f"{REPOS}/{REPO_REF}"
WEB = f"{WEB_HOST}/code/in/acme/widget"
PARENT_REF = "cr_8kq2m9xd"
ORIGIN = f"{INTERNAL_HOST}/acme/widget.git"


# ── Refused flags ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "option", "reason"),
    [
        (
            ["repo", "fork", "acme/widget", "--default-branch-only"],
            "--default-branch-only",
            "a Code fork copies every branch",
        ),
        (["browse", "--wiki"], "--wiki", "Code has no wikis"),
        (["browse", "--actions=true"], "--actions", "Code has no Actions"),
        (["issue", "list", "--search", "is:open"], "--search", "Code has no search syntax yet"),
        (["issue", "ls", "--template", "{{.title}}"], "--template", "rvs has no Go templates"),
        (["pr", "list", "--search=review:required"], "--search", "Code has no search syntax yet"),
        (
            ["config", "get", "git_protocol", "--host", "git.rvsta.sh"],
            "--host",
            "one git_protocol applies to every profile and Git host",
        ),
        (["repo", "edit", "--enable-wiki"], "--enable-wiki", "Code has no wikis"),
        (["issue", "create", "--type", "Bug"], "--type", "Code has no issue types"),
        (
            ["api", "repositories", "--paginate", "--slurp"],
            "--slurp",
            "--paginate prints each page as it comes",
        ),
        (
            ["api", "repositories", "--hostname", "github.com"],
            "--hostname",
            "the profile names the Ravenstash API",
        ),
        (["browse", "-w"], "-w", "Code has no wikis"),
        (
            ["repo", "create", "widget", "-t", "core"],
            "-t",
            "a Team is not granted access at creation",
        ),
        (["repo", "create", "widget", "-p", "base"], "-p", "Code has no template repositories"),
    ],
)
def test_refused_gh_flags_exit_2_with_the_reason(
    code_env: CodeEnv, args: list[str], option: str, reason: str
) -> None:
    result = code_env.invoke(*args, root_json=True)

    assert result.exit_code == 2, result.output
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "UsageInvalid"
    assert envelope["message"] == f"{option} is not supported: {reason}."
    assert envelope["details"] == {"option": option}
    assert code_env.requests() == []


def test_a_refusal_names_what_to_do_instead(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "list", "--search", "is:open")

    assert result.exit_code == 2
    assert "Error: --search is not supported: Code has no search syntax yet." in result.stderr
    assert "Filter with --state, --base, --head, --author, --assignee" in result.stderr


def test_an_unknown_flag_is_still_clicks_error(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "fork", "--no-such-flag")

    assert result.exit_code == 2
    assert "No such option: --no-such-flag" in result.stderr


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["gpg-key", "add", "--title", "laptop"], "--title"),
        (["auth", "setup-git", "--force"], "--force"),
    ],
)
def test_top_level_commands_refuse_gh_flags(
    code_env: CodeEnv, args: list[str], option: str
) -> None:
    from rvs.cli import app

    result = runner.invoke(app, ["--json", *args])

    assert result.exit_code == 2, result.output
    envelope = json.loads(result.stderr)
    assert envelope["message"].startswith(f"{option} is not supported: ")
    assert envelope["hint"]


def _command(path: tuple[str, ...]) -> Any:
    from rvs.cli import app
    from typer._click.core import Context
    from typer.main import get_command

    command: Any = get_command(app)
    words = path if path[0] in {"gpg-key", "auth", "ci"} else ("code", *path)
    for word in words:
        command = command.get_command(Context(command), word)
        assert command is not None, (path, word)
    return command


def test_every_refusal_is_for_a_command_without_that_option() -> None:
    for path, refused in gh_flags.REFUSED.items():
        command = _command(path)
        visible = {
            name
            for param in command.params
            if not getattr(param, "hidden", False)
            for name in getattr(param, "opts", ())
        }
        for option, refusal in refused.items():
            assert option.startswith("--"), (path, option)
            assert option not in visible, (path, option)
            assert not refusal.reason.endswith("."), (path, option)


# ── repo ─────────────────────────────────────────────────────────────────────


def _personal_namespace(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"account_ref": PERSONAL_REF, "limit": 100},
        json=page(
            [
                namespace(
                    "me",
                    ref="in_mmmmmmmm",
                    account_ref=PERSONAL_REF,
                    account_handle="me",
                    account_type="personal",
                )
            ]
        ),
    )


def test_create_sets_the_homepage_and_turns_issues_off(code_env: CodeEnv) -> None:
    _personal_namespace(code_env)
    created = git_repository("widget", "me")
    code_env.add(
        "POST", REPOS, match_json={"namespace_ref": "in_mmmmmmmm", "name": "widget"}, json=created
    )
    code_env.add(
        "PATCH",
        DETAIL,
        match_json={
            "website": "https://widget.example.test",
            "issues_enabled": False,
            "expected_revision": 4,
        },
        json={**created, "website": "https://widget.example.test", "revision": 5},
    )

    result = code_env.invoke(
        "repo",
        "create",
        "widget",
        "--homepage",
        "https://widget.example.test",
        "--disable-issues",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["homepageUrl"] == "https://widget.example.test"


def test_edit_switches_issues(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "PATCH",
        DETAIL,
        match_json={"issues_enabled": False, "expected_revision": 4},
        json=git_repository(),
    )

    result = code_env.invoke("repo", "edit", "acme/widget", "--enable-issues=false")

    assert result.exit_code == 0, result.output
    assert "Edited Git repository acme/widget" in result.stdout


def test_a_server_without_the_issues_switch_points_to_the_settings(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "PATCH",
        DETAIL,
        status=422,
        json=error(
            "ValidationFailed",
            "Validation failed",
            {"errors": [{"loc": ["body", "issues_enabled"], "type": "extra_forbidden"}]},
        ),
    )

    result = code_env.invoke("repo", "edit", "acme/widget", "--enable-issues", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "FeatureNotEnabled"
    assert envelope["hint"].endswith(f"{WEB}/settings")


def _served(code_env: CodeEnv, name: str) -> str:
    """A bare repository served for the clone URL ``<INTERNAL_HOST>/<name>``."""
    bare = code_env.bare_repository(name)
    url = f"{INTERNAL_HOST}/{name}"
    with code_env.git_config.open("a", encoding="utf-8") as config:
        config.write(f'[url "{bare.as_uri()}"]\n\tinsteadOf = {url}\n')
    return url


def _fork(**overrides: Any) -> dict[str, Any]:
    return git_repository(
        "widget",
        "me",
        is_fork=True,
        parent={
            "default_branch": "main",
            "deleted": False,
            "name": "widget",
            "namespace_name": "acme",
            "readable": True,
            "realm": "internal",
            "ref": PARENT_REF,
            "visibility": "private",
        },
        **overrides,
    )


def test_clone_of_a_fork_without_upstream(code_env: CodeEnv) -> None:
    fork = _fork(clone_https_url=_served(code_env, "fork.git"))
    code_env.resolve("me/widget", repository=fork)

    result = code_env.invoke("repo", "clone", "me/widget", "--no-upstream")

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", cwd=code_env.work / "widget") == "origin"
    assert code_env.requests("GET", DETAIL) == []


def test_clone_no_upstream_and_an_upstream_name_conflict(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "clone", "me/widget", "--no-upstream", "-u", "parent")

    assert result.exit_code == 2
    assert "Pass either --upstream-remote-name or --no-upstream, not both." in result.stderr


def test_delete_accepts_gh_cascading_fork_flag(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "DELETE",
        DETAIL,
        params={"confirm_name": "acme/widget", "expected_revision": 4},
        status=204,
    )

    result = code_env.invoke(
        "repo", "delete", "acme/widget", "--yes", "--accept-cascading-deletion-of-private-forks"
    )

    assert result.exit_code == 0, result.output
    assert "Deleted Git repository acme/widget" in result.stdout


def _sync_status(status: str) -> dict[str, Any]:
    return {
        "branch": "main",
        "head_oid": "a" * 40,
        "parent_full_name": "acme/widget",
        "parent_branch": "main",
        "parent_oid": "b" * 40,
        "ahead_by": 0,
        "behind_by": 0,
        "status": status,
        "can_fast_forward": False,
        "can_discard": True,
    }


def test_sync_source_must_be_the_parent(code_env: CodeEnv) -> None:
    code_env.resolve("me/widget", repository=_fork())
    code_env.detail(_fork())
    code_env.resolve("acme/widget", repository=git_repository(ref=PARENT_REF))
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync_status("up_to_date"))
    parent = code_env.invoke("repo", "sync", "me/widget", "--source", "acme/widget")

    code_env.resolve("me/widget", repository=_fork())
    code_env.detail(_fork())
    code_env.resolve(
        "other/widget", repository=git_repository("widget", "other", ref="cr_9other22")
    )
    other = code_env.invoke("repo", "sync", "me/widget", "-s", "other/widget", root_json=True)

    assert parent.exit_code == 0, parent.output
    assert "is up to date" in parent.stdout
    assert other.exit_code == 2
    envelope = json.loads(other.stderr)
    assert "a Code fork syncs only from its parent" in envelope["message"]
    assert envelope["hint"] == "Its parent is acme/widget."


# ── browse ───────────────────────────────────────────────────────────────────


def test_browse_releases_settings_and_blame(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    releases = code_env.invoke("browse", "-R", "acme/widget", "--releases")
    code_env.resolve("acme/widget")
    settings = code_env.invoke("browse", "-R", "acme/widget", "-s")
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{DETAIL}/contents",
        params={"path": "src/app.py", "ref": "main"},
        json={"type": "file"},
    )
    blame = code_env.invoke("browse", "-R", "acme/widget", "--blame", "src/app.py:3")

    assert releases.stdout.strip() == f"{WEB}/releases"
    assert settings.stdout.strip() == f"{WEB}/settings"
    assert blame.stdout.strip() == f"{WEB}/blame/main/src/app.py#L3"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--blame"], "--blame needs a file: PATH or PATH:LINE."),
        (["--releases", "README.md"], "--releases takes no path, commit, --branch, or --commit."),
        (["--releases", "--settings"], "Pass either --releases or --settings, not both."),
        (["--settings", "--blame", "a.py"], "Pass either --settings or --blame, not both."),
    ],
)
def test_browse_page_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("browse", "-R", "acme/widget", *args)

    assert result.exit_code == 2
    assert message in result.stderr


# ── pr and issue create ──────────────────────────────────────────────────────


def test_pr_create_web_opens_the_new_pull_request_page(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{DETAIL}/pull-request-templates",
        json={"items": [{"file_name": "bug.md", "path": ".github/PULL_REQUEST_TEMPLATE/bug.md"}]},
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "--head", "feature", "-T", "bug.md", "--web"
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"{WEB}/pulls/new?base=main&head=feature&template=bug.md"
    assert code_env.requests("POST") == []


def test_pr_create_web_takes_no_title(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "create", "--web", "--title", "x", "--label", "bug")

    assert result.exit_code == 2
    assert "--web opens the new pull request page, which takes no --title, --label." in (
        result.stderr
    )


def test_pr_create_editor_reads_the_title_and_body(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts: list[str] = []

    def edit(initial: str, **_: Any) -> str:
        starts.append(initial)
        return "\nAdd the widget\n\n\nIt adds the widget.\n"

    monkeypatch.setattr(gitlocal, "edit_text", edit)
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        PULLS,
        match_json={"title": "Add the widget", "head": "feature", "body": "It adds the widget."},
        status=201,
        json={"number": 7, "html_url": f"{WEB}/pull/7"},
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "--head", "feature", "-b", "Draft text", "--editor"
    )

    assert result.exit_code == 0, result.output
    assert starts == ["\n\nDraft text"]
    assert result.stdout.strip() == f"{WEB}/pull/7"


def test_issue_create_editor(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, **_: initial + "Body\n")
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        f"{DETAIL}/issues",
        match_json={"title": "Broken", "body": "Body"},
        status=201,
        json={"number": 3, "html_url": f"{WEB}/issues/3"},
    )

    result = code_env.invoke("issue", "create", "-R", "acme/widget", "-t", "Broken", "-e")

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"{WEB}/issues/3"


def test_editor_and_web_exclude_each_other(code_env: CodeEnv) -> None:
    for command in ("issue", "pr"):
        result = code_env.invoke(command, "create", "--editor", "--web")
        assert result.exit_code == 2
        assert "Pass either --editor or --web, not both." in result.stderr


# ── pr list, checks, diff ────────────────────────────────────────────────────


def test_pr_list_by_assignee(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_person(code_env, "bob")
    code_env.add(
        "GET",
        PULLS,
        any_params=True,
        json=page(
            [
                pull_summary(9, assignees=[code_person("carol")], title="Not Bob's"),
                pull_summary(7, assignees=[code_person("bob")]),
            ]
        ),
    )

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "--assignee", "bob")

    assert result.exit_code == 0, result.output
    assert [row.split("\t")[0] for row in result.stdout.splitlines()] == ["7"]
    (request,) = code_env.requests("GET", PULLS)
    assert request.url.params["assignee"] == "pr_bob"


def test_pr_list_web(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    opened = code_env.invoke("pr", "list", "-R", "acme/widget", "--web")
    filtered = code_env.invoke("pr", "list", "--web", "--author", "bob")

    assert opened.stdout.strip() == f"{WEB}/pulls"
    assert filtered.exit_code == 2
    assert "--web opens the pull requests page without filters." in filtered.stderr


def test_pr_checks_and_diff_web(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    checks = code_env.invoke("pr", "checks", "7", "-R", "acme/widget", "--web")
    code_env.resolve("acme/widget")
    add_pull(code_env)
    diff = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", "-w")

    assert checks.stdout.strip() == f"{WEB}/pull/7"
    assert diff.stdout.strip() == f"{WEB}/pull/7/files"


def _file(path: str, old_path: str | None = None) -> dict[str, Any]:
    return {
        "additions": 1,
        "binary": False,
        "deletions": 0,
        "old_path": old_path,
        "patch": f"@@ -0,0 +1 @@\n+{path}\n",
        "path": path,
        "status": "renamed" if old_path else "added",
    }


def test_pr_diff_exclude_from_the_api(code_env: CodeEnv) -> None:
    files = [
        _file("ci/build.yml"),
        _file("src/app.py"),
        _file("src/gen/api.generated.py"),
        _file("docs/new.md", old_path="docs/old.yml"),
    ]
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=page(files))

    result = code_env.invoke(
        "pr",
        "diff",
        "7",
        "-R",
        "acme/widget",
        "--name-only",
        "-e",
        "*.yml",
        "--exclude",
        "*.generated.*",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "src/app.py\n"


def test_pr_diff_exclude_with_local_commits(code_env: CodeEnv) -> None:
    bare = code_env.bare_repository("widget.git")
    source = code_env.work / "widget.git-source"
    code_env.git("checkout", "-q", "-b", "feature", cwd=source)
    for name in ("app.py", "build.yml"):
        (source / name).write_text(f"{name}\n", encoding="utf-8")
    code_env.git("add", ".", cwd=source)
    code_env.git("commit", "-q", "-m", "Add files", cwd=source)
    code_env.git("push", "-q", str(bare), "feature", cwd=source)
    head = code_env.git("rev-parse", "HEAD", cwd=source)
    checkout = code_env.work / "checkout"
    code_env.git("clone", "-q", str(bare), str(checkout))
    code_env.git("fetch", "-q", "origin", "feature", cwd=checkout)
    code_env.git("remote", "set-url", "origin", ORIGIN, cwd=checkout)
    base = code_env.git("rev-parse", "main", cwd=checkout)
    code_env.monkeypatch.chdir(checkout)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_oid=head, merge_base_oid=base)

    result = code_env.invoke("pr", "diff", "7", "--exclude", "*.yml")

    assert result.exit_code == 0, result.output
    assert "+app.py" in result.stdout
    assert "build.yml" not in result.stdout


def test_pr_diff_exclude_from_a_subdirectory_and_on_renames(code_env: CodeEnv) -> None:
    repository = code_env.work / "local"
    (repository / "sub").mkdir(parents=True)
    code_env.git("init", "-q", cwd=repository)
    for name, text in (
        ("sub/a.txt", "a\n"),
        ("top.txt", "t\n"),
        ("old.lock", "lock\n" * 20),
        ("x.lock", "x\n"),
    ):
        (repository / name).write_text(text, encoding="utf-8")
    code_env.git("add", ".", cwd=repository)
    code_env.git("commit", "-q", "-m", "One", cwd=repository)
    base = code_env.git("rev-parse", "HEAD", cwd=repository)
    (repository / "sub" / "a.txt").write_text("a\nb\n", encoding="utf-8")
    (repository / "top.txt").write_text("t\nu\n", encoding="utf-8")
    (repository / "x.lock").write_text("x\ny\n", encoding="utf-8")
    code_env.git("mv", "old.lock", "sub/new.txt", cwd=repository)
    code_env.git("commit", "-q", "-am", "Two", cwd=repository)
    head = code_env.git("rev-parse", "HEAD", cwd=repository)

    # From a subdirectory, the whole pull request; the rename's old path matches.
    text = pr_git.local_diff(
        base,
        head,
        name_only=True,
        patch=False,
        color="never",
        exclude=["*.lock"],
        cwd=repository / "sub",
    )

    assert text.splitlines() == ["sub/a.txt", "top.txt"]


def test_diffs_on_a_terminal_keep_colors_and_neutralize_other_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "\x1b[32m+ok\x1b[m\n+title\x1b]0;pwned\x07 \x1b[2J\n"

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    terminal = Terminal()
    monkeypatch.setattr("sys.stdout", terminal)
    diffs.write_text(text)
    verbatim = Terminal()
    monkeypatch.setattr("sys.stdout", verbatim)
    diffs.write_text(text, allow_escape_sequences=True)

    assert terminal.getvalue() == "\x1b[32m+ok\x1b[m\n+title\ufffd]0;pwned\ufffd \ufffd[2J\n"
    assert verbatim.getvalue() == text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("\x1b[31mred", "\x1b[31mred\x1b[0m"),
        ("\x1b[0;1mbold\x1b[0m plain", "\x1b[0;1mbold\x1b[0m plain"),
        ("passed\x1b[8m", "passed"),
        ("\x1b[31;08mhidden", "\x1b[31mhidden\x1b[0m"),
        ("\x1b[38;5;8mgray\x1b[m", "\x1b[38;5;8mgray\x1b[m"),
        ("\x1b[48;2;8;8;8;8mblack", "\x1b[48;2;8;8;8mblack\x1b[0m"),
    ],
    ids=["open", "closed", "conceal", "conceal-and-color", "color-8", "color-8-8-8-and-conceal"],
)
def test_a_line_hides_nothing_after_it(text: str, shown: str) -> None:
    assert diffs.neutralize(f"{text}\nfailure\n") == f"{shown}\nfailure\n"


def test_a_long_color_sequence_takes_no_time() -> None:
    numbers = ";".join(["38;5;8", "8", "1"] * 100_000)
    began = time.monotonic()

    shown = diffs.neutralize(f"\x1b[{numbers}mx")

    assert time.monotonic() - began < 1
    assert shown == f"\x1b[{';'.join(['38;5;8', '1'] * 100_000)}mx\x1b[0m"


def test_a_text_reaches_a_windows_pipe_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "+one\r\n+two → 東京\n"
    # As Python opens standard output there: the code page, and CR LF for each line end.
    pipe = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="\r\n")
    monkeypatch.setattr("sys.stdout", pipe)

    diffs.write_text(text)

    assert pipe.buffer.getvalue() == text.encode()


def test_pr_diff_allows_escape_sequences_on_request(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add("GET", f"{PULLS}/7/files", params={"limit": 100}, json=page([_file("a.py")]))

    result = code_env.invoke("pr", "diff", "7", "-R", "acme/widget", "--allow-escape-sequences")

    assert result.exit_code == 0, result.output
    assert "+a.py" in result.stdout


# ── comments ─────────────────────────────────────────────────────────────────


def _no_own_comment(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{DETAIL}/issues/12", json={"number": 12, "html_url": f"{WEB}/issues/12"})
    code_env.add("GET", "/v0/platform/me", json={"user": {"handle": "alice", "display_name": None}})
    code_env.add(
        "GET",
        f"{DETAIL}/issues/12/comments",
        params={"limit": 100},
        json=page([{"id": "c1", "author": code_person("bob"), "body": "hi", "deleted": False}]),
    )


def test_comment_edit_last_creates_one_if_none(code_env: CodeEnv) -> None:
    _no_own_comment(code_env)
    code_env.add(
        "POST",
        f"{DETAIL}/issues/12/comments",
        match_json={"body": "Done"},
        status=201,
        json={"id": "c2", "body": "Done", "mentions_not_notified": []},
    )

    result = code_env.invoke(
        "issue",
        "comment",
        "12",
        "-R",
        "acme/widget",
        "--edit-last",
        "--create-if-none",
        "-b",
        "Done",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"{WEB}/issues/12"


def test_create_if_none_needs_edit_last(code_env: CodeEnv) -> None:
    for command in ("issue", "pr"):
        result = code_env.invoke(command, "comment", "12", "--create-if-none", "-b", "x")
        assert result.exit_code == 2
        assert "--create-if-none works only with --edit-last." in result.stderr


# ── pr checkout --worktree ───────────────────────────────────────────────────


def _pull_served(code_env: CodeEnv) -> tuple[Path, str]:
    """A bare repository with ``feature``, served for the Code origin; a clone of it entered."""
    bare = code_env.bare_repository("widget.git")
    source = code_env.work / "widget.git-source"
    code_env.git("checkout", "-q", "-b", "feature", cwd=source)
    (source / "widget.py").write_text("x = 1\n", encoding="utf-8")
    code_env.git("add", "widget.py", cwd=source)
    code_env.git("commit", "-q", "-m", "Add widget", cwd=source)
    code_env.git("push", "-q", str(bare), "feature", cwd=source)
    head = code_env.git("rev-parse", "HEAD", cwd=source)
    with code_env.git_config.open("a", encoding="utf-8") as config:
        config.write(f'[url "{bare.as_uri()}"]\n\tinsteadOf = {ORIGIN}\n')
    checkout = code_env.work / "checkout"
    code_env.git("clone", "-q", str(bare), str(checkout))
    code_env.git("remote", "set-url", "origin", ORIGIN, cwd=checkout)
    code_env.monkeypatch.chdir(checkout)
    return checkout, head


def test_checkout_into_a_worktree_leaves_the_current_one(code_env: CodeEnv) -> None:
    checkout, head = _pull_served(code_env)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_oid=head)
    worktree = code_env.work / "review-7"

    result = code_env.invoke("pr", "checkout", "7", "--worktree", str(worktree))

    assert result.exit_code == 0, result.output
    assert code_env.git("branch", "--show-current", cwd=checkout) == "main"
    assert code_env.git("branch", "--show-current", cwd=worktree) == "feature"
    assert code_env.git("rev-parse", "HEAD", cwd=worktree) == head
    assert code_env.git("config", "branch.feature.merge", cwd=checkout) == "refs/heads/feature"


def test_checkout_into_a_detached_worktree(code_env: CodeEnv) -> None:
    _, head = _pull_served(code_env)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    add_pull(code_env, head_oid=head)
    worktree = code_env.work / "detached"

    result = code_env.invoke("pr", "checkout", "7", "--worktree", str(worktree), "--detach")

    assert result.exit_code == 0, result.output
    assert code_env.git("branch", "--show-current", cwd=worktree) == ""
    assert code_env.git("rev-parse", "HEAD", cwd=worktree) == head


# ── release download ─────────────────────────────────────────────────────────

SIGNED_URL = "https://storage.example.test/archive?X-Signature=secret"


def test_release_download_archive(code_env: CodeEnv, tmp_path: Path) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{DETAIL}/releases/tags/v1.0", json={"tag_name": "v1.0", "assets": []})
    code_env.add(
        "GET",
        f"{DETAIL}/zipball/v1.0",
        json={"filename": "widget-v1.0.zip", "format": "zip", "ref": "v1.0", "url": SIGNED_URL},
    )
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=b"PK zip")

    result = code_env.invoke(
        "release", "download", "v1.0", "-R", "acme/widget", "--archive", "zip", "-D", str(tmp_path)
    )

    assert result.exit_code == 0, result.output
    assert (tmp_path / "widget-v1.0.zip").read_bytes() == b"PK zip"


@pytest.mark.parametrize("allow", [False, True])
def test_release_download_archive_to_stdout_takes_allow_escape_sequences(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch, allow: bool
) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{DETAIL}/releases/tags/v1.0", json={"tag_name": "v1.0", "assets": []})
    code_env.add(
        "GET",
        f"{DETAIL}/tarball/v1.0",
        json={"filename": "widget-v1.0.tar.gz", "format": "tar.gz", "url": SIGNED_URL},
    )
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(
        release_files, "save", lambda url, destination, **kwargs: saved.append(kwargs)
    )
    flags = ["--allow-escape-sequences"] if allow else []

    result = code_env.invoke(
        "release", "download", "v1.0", "-R", "acme/widget", "-A", "tar.gz", "-O", "-", *flags
    )

    assert result.exit_code == 0, result.output
    assert [options["allow_escape_sequences"] for options in saved] == [allow]


def test_release_download_archive_usage(code_env: CodeEnv) -> None:
    wrong = code_env.invoke("release", "download", "v1.0", "--archive", "rar")
    both = code_env.invoke("release", "download", "v1.0", "-A", "zip", "-p", "*.tgz")

    assert wrong.exit_code == 2 and 'Invalid value "rar" for --archive' in wrong.stderr
    assert both.exit_code == 2 and "Pass either --archive or --pattern, not both." in both.stderr


def test_release_files_on_a_terminal_have_controls_neutralized() -> None:
    target = io.BytesIO()
    safe = release_files._TerminalSafe(target)

    assert safe.write(b"ok\t1\r\n\x1b]52;c;x\x07\x7f\xc3\xa9") == 18
    assert target.getvalue() == b"ok\t1\r\n?]52;c;x??\xc3\xa9"
