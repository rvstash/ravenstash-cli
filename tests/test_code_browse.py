"""`rvs code browse`: the server's web address with a view suffix, opened only in a terminal."""

import json
from typing import TYPE_CHECKING

import pytest
from code_support import REPO_REF, error, git_repository, needs_git
from rvs.code import browse


if TYPE_CHECKING:
    from code_support import CodeEnv


WEB = "https://app.ravenstash.com/code/in/acme/widget"
CONTENTS = f"/v0/code/repositories/{REPO_REF}/contents"


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []
    monkeypatch.setattr(browse, "_open_url", lambda url: urls.append(url) or True)
    return urls


def test_prints_the_web_address_without_opening_outside_a_terminal(
    code_env: CodeEnv, opened: list[str]
) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("browse", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == WEB
    assert opened == []


def test_opens_in_a_terminal_unless_no_browser(code_env: CodeEnv, opened: list[str]) -> None:
    code_env.interactive()
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")

    code_env.invoke("browse", "-R", "acme/widget")
    code_env.invoke("browse", "-R", "acme/widget", "-n")

    assert opened == [WEB]


def test_failed_browser_is_a_warning(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    code_env.interactive()
    monkeypatch.setattr(browse, "_open_url", lambda url: False)
    code_env.resolve("acme/widget")

    result = code_env.invoke("browse", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "Could not open a browser" in result.stderr


def test_json_and_global_addresses_come_from_the_server(code_env: CodeEnv) -> None:
    global_repo = git_repository(
        "site", "acme", realm="global", html_url="https://git.ravenstash.com/acme/site"
    )
    code_env.resolve("acme/site", repository=global_repo)

    result = code_env.invoke("browse", "-R", "acme/site", root_json=True)

    assert json.loads(result.stdout) == {"url": "https://git.ravenstash.com/acme/site"}


@pytest.mark.parametrize("address", [None, "javascript:x", f"{WEB}\x1b]0;x\x07", f"{WEB} -n"])
def test_missing_or_unusable_web_address(code_env: CodeEnv, address: str | None) -> None:
    code_env.resolve("acme/widget", repository=git_repository() | {"html_url": address})

    result = code_env.invoke("browse", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "did not send the web address of this Git repository" in result.stderr
    assert "\x1b" not in result.output


def test_branch_commit_and_line_suffixes(code_env: CodeEnv) -> None:
    sha = "a" * 40
    for _ in range(5):
        code_env.resolve("acme/widget")

    branch = code_env.invoke("browse", "-R", "acme/widget", "-b", "feature/x")
    commit = code_env.invoke("browse", "-R", "acme/widget", sha)
    commit_option = code_env.invoke("browse", "-R", "acme/widget", "--commit", "abc1234")
    line = code_env.invoke("browse", "-R", "acme/widget", "src/app.py:12", "-b", "dev")
    commit_path = code_env.invoke("browse", "-R", "acme/widget", "src/app.py:3", "-c", sha.upper())

    assert branch.stdout.strip() == f"{WEB}/tree/feature/x"
    assert commit.stdout.strip() == f"{WEB}/commit/{sha}"
    assert commit_option.stdout.strip() == f"{WEB}/commit/abc1234"
    assert line.stdout.strip() == f"{WEB}/blob/dev/src/app.py#L12"
    assert commit_path.stdout.strip() == f"{WEB}/blob/{sha}/src/app.py#L3"


def test_paths_outside_a_checkout_ask_the_server(code_env: CodeEnv) -> None:
    for _ in range(3):
        code_env.resolve("acme/widget")
    code_env.add("GET", CONTENTS, params={"path": "docs", "ref": "main"}, json={"type": "dir"})
    code_env.add(
        "GET", CONTENTS, params={"path": "docs/a b.md", "ref": "main"}, json={"type": "file"}
    )
    code_env.add(
        "GET",
        CONTENTS,
        params={"path": "nope", "ref": "main"},
        status=404,
        json=error("NotFound", "No such path"),
    )

    folder = code_env.invoke("browse", "-R", "acme/widget", "docs")
    file = code_env.invoke("browse", "-R", "acme/widget", "docs/a b.md")
    missing = code_env.invoke("browse", "-R", "acme/widget", "nope")

    assert folder.stdout.strip() == f"{WEB}/tree/main/docs"
    assert file.stdout.strip() == f"{WEB}/blob/main/docs/a%20b.md"
    assert missing.exit_code == 1
    assert "No file or folder nope at main in acme/widget." in missing.stderr


def test_paths_inside_a_checkout_are_relative_to_the_current_folder(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = code_env.checkout({"origin": "git@git.rvsta.sh:acme/widget.git"})
    (checkout / "pkg" / "sub").mkdir(parents=True)
    (checkout / "pkg" / "main.go").write_text("package main\n", encoding="utf-8")
    monkeypatch.chdir(checkout / "pkg")
    for _ in range(5):
        code_env.resolve("acme/widget")

    file = code_env.invoke("browse", "main.go")
    line = code_env.invoke("browse", "main.go:7")
    folder = code_env.invoke("browse", "sub")
    here = code_env.invoke("browse", ".")
    root = code_env.invoke("browse", "..")

    assert file.stdout.strip() == f"{WEB}/blob/main/pkg/main.go"
    assert line.stdout.strip() == f"{WEB}/blob/main/pkg/main.go#L7"
    assert folder.stdout.strip() == f"{WEB}/tree/main/pkg/sub"
    assert here.stdout.strip() == f"{WEB}/tree/main/pkg"
    assert root.stdout.strip() == f"{WEB}/tree/main"


def test_commit_alone_is_the_checkout_head(code_env: CodeEnv) -> None:
    checkout = code_env.checkout({"origin": "git@git.rvsta.sh:acme/widget.git"})
    head = code_env.git("rev-parse", "HEAD", cwd=checkout)
    short = head[:8]
    for _ in range(3):
        code_env.resolve("acme/widget")

    bare = code_env.invoke("browse", "--commit")
    short_form = code_env.invoke("browse", "-c", short)
    with_path = code_env.invoke("browse", "--commit", "README.md")

    assert bare.stdout.strip() == f"{WEB}/commit/{head}"
    assert short_form.stdout.strip() == f"{WEB}/commit/{head}"
    assert with_path.stdout.strip() == f"{WEB}/blob/{head}/README.md"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("-b", "dev", "-c", "abc1234"), "not both"),
        ((":5",), "A line number needs a file path"),
        (("--commit=not-a-sha",), "is not a commit"),
        pytest.param(("--commit",), "needs a checkout", marks=needs_git),
    ],
)
def test_usage_errors(code_env: CodeEnv, args: tuple[str, ...], message: str) -> None:
    if "-b" not in args:
        code_env.resolve("acme/widget")

    result = code_env.invoke("browse", "-R", "acme/widget", *args)

    assert result.exit_code == 2, result.output
    assert message in result.stderr


def test_public_flag_does_not_exist(code_env: CodeEnv) -> None:
    result = code_env.invoke("browse", "--public")

    assert result.exit_code == 2
