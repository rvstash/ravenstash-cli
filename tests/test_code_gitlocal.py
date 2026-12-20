"""git helpers of `rvs code`, run against real repositories in temporary directories."""

import os
import sys
from typing import TYPE_CHECKING

import pytest
from code_support import needs_git
from rvs import config as cfg_mod
from rvs.code import gitlocal
from rvs.code.errors import CodeError, UsageError


if TYPE_CHECKING:
    from code_support import CodeEnv


def test_remotes_as_configured_in_order_with_push_urls(code_env: CodeEnv) -> None:
    path = code_env.checkout(
        {
            "upstream": "git@git.rvsta.sh:a/b.git",
            "origin": "https://git.rvsta.sh/acme/widget.git",
            "my.fork": "https://git.rvsta.sh/me/widget.git",
        }
    )
    code_env.git(
        "remote", "set-url", "--push", "origin", "https://git.rvsta.sh/me/widget.git", cwd=path
    )
    # A mirror rewrite changes what git fetches from, not the Git repository the remote names.
    code_env.git("config", "url.file:///mirror/.insteadOf", "https://git.rvsta.sh/", cwd=path)

    found = gitlocal.remotes(path)

    assert found == [
        gitlocal.Remote("upstream", "git@git.rvsta.sh:a/b.git", "git@git.rvsta.sh:a/b.git"),
        gitlocal.Remote(
            "origin", "https://git.rvsta.sh/acme/widget.git", "https://git.rvsta.sh/me/widget.git"
        ),
        gitlocal.Remote(
            "my.fork", "https://git.rvsta.sh/me/widget.git", "https://git.rvsta.sh/me/widget.git"
        ),
    ]
    assert gitlocal.checkout_root(path) == path.resolve()


@needs_git
def test_outside_a_checkout_there_is_nothing(code_env: CodeEnv) -> None:
    assert gitlocal.remotes(code_env.work) is None
    assert gitlocal.checkout_root(code_env.work) is None
    assert gitlocal.current_branch(code_env.work) is None
    assert gitlocal.head_commit(code_env.work) is None
    assert gitlocal.full_commit("abc1234", code_env.work) is None
    # A full object ID needs no checkout.
    assert gitlocal.full_commit("A" * 40, code_env.work) == "a" * 40


@pytest.mark.parametrize(
    ("value", "object_id", "hex_prefix"),
    [
        ("a" * 40, True, True),
        ("B" * 64, True, True),
        ("abc1", False, True),
        ("abc", False, False),
        ("a" * 41, False, True),
        ("a" * 65, False, False),
        ("g" * 40, False, False),
        ("a" * 40 + "\n", False, False),
        ("", False, False),
    ],
)
def test_object_id_shapes(value: str, *, object_id: bool, hex_prefix: bool) -> None:
    assert gitlocal.is_object_id(value) is object_id
    assert gitlocal.is_hex_prefix(value) is hex_prefix


def test_branch_upstream_and_commits(code_env: CodeEnv) -> None:
    bare = code_env.bare_repository()
    path = code_env.checkout({"origin": bare.as_uri()})
    code_env.git("fetch", "-q", "origin", cwd=path)
    code_env.git("branch", "-q", "--set-upstream-to=origin/main", "main", cwd=path)
    head = code_env.git("rev-parse", "HEAD", cwd=path)

    assert gitlocal.current_branch(path) == "main"
    assert gitlocal.branch_upstream("main", path) == ("origin", "main")
    assert gitlocal.branch_upstream("other", path) is None
    assert gitlocal.head_commit(path) == head
    assert gitlocal.resolve_commit(head[:8], path) == head
    assert gitlocal.resolve_commit("no-such-branch", path) is None
    assert gitlocal.resolve_commit("--all", path) is None
    assert gitlocal.full_commit(head[:8], path) == head
    assert gitlocal.full_commit("main", path) == head
    assert gitlocal.full_commit("--all", path) is None
    assert gitlocal.config_value("remote.origin.url", path) == bare.as_uri()
    code_env.git("checkout", "-q", "--detach", cwd=path)
    assert gitlocal.current_branch(path) is None


@needs_git
def test_failed_git_raises_git_failed(code_env: CodeEnv) -> None:
    with pytest.raises(CodeError) as raised:
        gitlocal.run_git(["rev-parse", "--verify", "nope"], cwd=code_env.work)

    assert raised.value.code == "GitFailed"
    assert raised.value.details == {"exit_code": 128}


def test_interactive_git_ends_rvs_with_git_status(code_env: CodeEnv) -> None:
    path = code_env.checkout()

    assert gitlocal.run_git_interactive(["status", "--short"], cwd=path) == 0
    with pytest.raises(SystemExit) as raised:
        gitlocal.run_git_or_exit(["rev-parse", "--verify", "--quiet", "nope"], cwd=path)
    assert raised.value.code == 1


def test_missing_git_is_reported(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitlocal, "find_program", lambda name: None)

    assert gitlocal.git_available() is False
    assert gitlocal.checkout_root() is None
    assert gitlocal.rvs_helper_configured("https://git.rvsta.sh") is False
    with pytest.raises(CodeError) as raised:
        gitlocal.git_executable()
    assert raised.value.code == "GitNotFound"


def test_rvs_credential_helper_detection(code_env: CodeEnv) -> None:
    assert gitlocal.rvs_helper_configured("https://git.rvsta.sh") is False
    code_env.git(
        "config",
        "--global",
        "credential.https://git.rvsta.sh.helper",
        "/usr/local/bin/rvs git-credential-rvs",
    )

    assert gitlocal.rvs_helper_configured("https://git.rvsta.sh") is True
    assert gitlocal.rvs_helper_configured("https://git.ravenstash.com") is False

    # A helper entry that clears it in the checkout wins, as git reads them.
    checkout = code_env.work / "checkout"
    code_env.git("init", "-q", str(checkout))
    code_env.git("config", "credential.helper", "", cwd=checkout)
    assert gitlocal.rvs_helper_configured("https://git.rvsta.sh", checkout) is False


@needs_git
def test_git_versions(code_env: CodeEnv) -> None:
    version = gitlocal.git_version()

    assert version is not None and version >= (2, 0, 0)
    assert gitlocal.version_below((2, 29, 9), "2.30.0")
    assert not gitlocal.version_below((2, 30, 0), "2.30")
    assert gitlocal.version_below((1, 9, 0), "2")


def test_git_protocol_flags_and_saved_choice(code_env: CodeEnv) -> None:
    assert gitlocal.effective_git_protocol() == "https"
    assert gitlocal.effective_git_protocol(ssh=True) == "ssh"
    cfg_mod.set_git_protocol("ssh")
    assert gitlocal.effective_git_protocol() == "ssh"
    assert gitlocal.effective_git_protocol(https=True) == "https"
    with pytest.raises(UsageError, match="not both"):
        gitlocal.effective_git_protocol(https=True, ssh=True)


def test_editor_follows_git(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without settings git answers with its built-in default ("vi", or "editor" on Debian).
    assert gitlocal.editor_command()
    monkeypatch.setenv("EDITOR", "nano")
    assert gitlocal.editor_command() == "nano"
    code_env.git("config", "--global", "core.editor", "ed")
    assert gitlocal.editor_command() == "ed"
    monkeypatch.setattr(gitlocal, "git_available", lambda: False)
    monkeypatch.setenv("VISUAL", "emacs")
    assert gitlocal.editor_command() == "emacs"
    monkeypatch.delenv("VISUAL")
    monkeypatch.delenv("EDITOR")
    assert gitlocal.editor_command() == ("notepad" if os.name == "nt" else "vi")


def test_edit_text_returns_what_the_editor_saved(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        # The editor line runs in cmd.exe there, which has no sh -c.
        script = code_env.tmp_path / "editor.py"
        script.write_text(
            "import sys\nwith open(sys.argv[1], 'a') as f:\n    f.write('edited\\n')\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("GIT_EDITOR", f'"{sys.executable}" "{script}"')
    else:
        monkeypatch.setenv("GIT_EDITOR", "sh -c 'echo edited >> \"$1\"' sh")

    assert gitlocal.edit_text("Title\n") == "Title\nedited\n"

    monkeypatch.setenv("GIT_EDITOR", "false")
    with pytest.raises(CodeError) as raised:
        gitlocal.edit_text("Title\n")
    assert raised.value.code == "EditorFailed"
