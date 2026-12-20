"""The Claude Code hook's Git rules: credential exposure and `rvs auth setup-git` advice."""

import io
import json
import os
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from code_support import needs_git
from rvs.code import credential_config, hostconfig
from rvs.integrations import claude_code, guard
from rvs.integrations.shell import split


if TYPE_CHECKING:
    from pathlib import Path


# The advice reads git's configuration with git itself.
pytestmark = needs_git
MODE = claude_code.MODE_VARIABLE
MODES = ["redirect", "rewrite", "advise", "off", None]
GIT_TOKEN = "rvs_cgt_" + "G" * 40
ACCOUNT_TOKEN = "rvs_ust" + "A" * 43


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch) -> Path:
    """An rvs home with one dev profile, and a git configuration of its own."""
    home = tmp_path / "rvs-home"
    home.mkdir()
    (home / "config.toml").write_text(
        'default_profile = "default"\n'
        "[profiles.default]\n"
        'api_url = "https://api.example.test"\n'
        "[profiles.dev]\n"
        'api_url = "http://localhost:8000"\n'
        "[profiles.dev.code.git_hosts]\n"
        'internal = "http://localhost:6021"\n'
        'global = "http://localhost:6022"\n'
        "[[profiles.dev.code.web_git_bases]]\n"
        'realm = "internal"\n'
        'base = "http://localhost:6010/code/in"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RVS_HOME", str(home))
    git_config = tmp_path / "gitconfig"
    git_config.write_text("[user]\n\tname = Test\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    return git_config


def hook(command: str, mode: str | None = "redirect", cwd: str | None = None) -> dict | None:
    environ = {} if mode is None else {MODE: mode}
    payload: dict[str, Any] = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = cwd
    result = claude_code.pre_tool_use(payload, environ, io.StringIO())
    if result is not None:
        assert '"allow"' not in json.dumps(result)
    return result


def decision(result: dict | None) -> str | None:
    return None if result is None else result["hookSpecificOutput"].get("permissionDecision")


def reason(result: dict | None) -> str:
    assert result is not None
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def context(result: dict | None) -> str:
    assert result is not None
    return result["hookSpecificOutput"]["additionalContext"]


def configure_helper(git_config: Path, base_url: str) -> None:
    for args in (
        ["--add", f"credential.{base_url}.helper", ""],
        ["--add", f"credential.{base_url}.helper", "!'/usr/local/bin/git-credential-rvs'"],
        [f"credential.{base_url}.useHttpPath", "true"],
    ):
        subprocess.run(
            ["git", "config", "--file", str(git_config), *args],
            check=True,
            env=dict(os.environ),
        )


# ── deny ─────────────────────────────────────────────────────────────────────


DENIED = {
    # git credential fill or approve for a Git host.
    "printf 'protocol=https\\nhost=git.rvsta.sh\\n\\n' | git credential fill": "fill",
    "echo url=https://git.ravenstash.com/acme/widget.git | git credential fill": "fill",
    "git credential fill <<EOF\nprotocol=https\nhost=GIT.RVSTA.SH\nEOF": "fill",
    "git -C repo -c credential.helper=store credential approve <<'EOF'\n"
    "url=https://git.rvsta.sh/acme/widget.git\nEOF": "approve",
    "printf 'protocol=http\\nhost=localhost:6022\\n' | git credential fill": "fill",
    "bash -c 'echo host=git.rvsta.sh | git credential fill'": "fill",
    # A web address where the credential helper also mints Git tokens.
    "echo url=http://localhost:6010/code/in/acme/widget | git credential fill": "fill",
    # The helper itself, called directly or through git.
    "git-credential-rvs get": "git-credential-rvs",
    "printf 'protocol=https\\nhost=git.rvsta.sh\\n' | /usr/bin/git-credential-rvs get": (
        "git-credential-rvs"
    ),
    "git-credential-rvs.exe --profile dev get": "git-credential-rvs",
    "git credential-rvs get": "git credential-rvs",
    "sh -c 'git-credential-rvs get'": "git-credential-rvs",
    # Tokens in commands and remote URLs.
    f"git clone https://__token__:{GIT_TOKEN}@git.rvsta.sh/acme/widget.git": "token",
    f"git remote set-url origin https://ann:{ACCOUNT_TOKEN}@git.ravenstash.com/a/b.git": "token",
    f'curl -H "Authorization: Bearer {ACCOUNT_TOKEN}" https://api.ravenstash.com/v0/me': "token",
    f"cat > creds <<EOF\npassword={GIT_TOKEN}\nEOF": "token",
    # Unredacted git traces.
    "GIT_TRACE_REDACT=0 GIT_TRACE=1 git fetch": "redaction",
    "GIT_TRACE_REDACT=false GIT_CURL_VERBOSE=1 git push": "redaction",
    "export GIT_TRACE_REDACT=0; GIT_TRACE_CURL=1 git clone https://git.rvsta.sh/a/b.git": (
        "redaction"
    ),
    "env GIT_TRACE_REDACT= GIT_TRACE_PACKET=1 git fetch": "redaction",
    "GIT_TRACE2_EVENT=/tmp/trace GIT_TRACE_REDACT=no git ls-remote origin": "redaction",
    "export GIT_TRACE=1 GIT_TRACE_REDACT=00 && git pull": "redaction",
}
REASONS = {
    "fill": "`git credential fill` prints the Git token for",
    "approve": "`git credential approve` hands a Git token for",
    "git-credential-rvs": "`git-credential-rvs` prints a Ravenstash Git token",
    "git credential-rvs": "`git credential-rvs` runs git-credential-rvs",
    "token": "it contains a Ravenstash token",
    "redaction": "it turns off the redaction of git traces",
}


@pytest.mark.parametrize("command", list(DENIED))
@pytest.mark.parametrize("mode", MODES)
def test_git_credential_exposure_is_denied(command: str, mode: str | None) -> None:
    result = hook(command, mode)

    assert decision(result) == "deny", command
    assert reason(result).startswith("Ravenstash credential guard")
    assert REASONS[DENIED[command]] in reason(result)


def test_the_denied_host_is_named() -> None:
    assert "for git.ravenstash.com" in reason(
        hook("echo url=https://git.ravenstash.com/a/b.git | git credential fill")
    )
    assert "for localhost:6022" in reason(
        hook("printf 'protocol=http\\nhost=localhost:6022\\n' | git credential fill")
    )


NOT_DENIED = [
    "git status",
    "git push",
    "git push origin main",
    "git clone https://github.com/acme/widget.git",
    "printf 'protocol=https\\nhost=github.com\\n' | git credential fill",
    "echo url=https://git.rvsta.sh.example.test/a.git | git credential fill",
    "printf 'protocol=http\\nhost=localhost:6023\\n' | git credential fill",
    "printf 'host=git.rvsta.sh\\n' | git credential reject",
    "git credential-cache exit",
    "git config --global --get-all credential.https://git.rvsta.sh.helper",
    "which git-credential-rvs",
    "rvs auth setup-git",
    "rvs auth setup-git --unset",
    "GIT_TRACE=1 git fetch",
    "GIT_TRACE_REDACT=0 git fetch",
    "GIT_TRACE_REDACT=1 GIT_TRACE=1 git fetch",
    "GIT_TRACE_REDACT=0 GIT_TRACE=0 git fetch",
    "GIT_TRACE_REDACT=0 GIT_CURL_VERBOSE=false git fetch",
    "grep -rn rvs_ust README.md",
    "grep -rn 'rvs_cgt_[A-Za-z0-9]' src",
]


@pytest.mark.parametrize("command", NOT_DENIED)
def test_plain_git_is_not_denied(command: str) -> None:
    for mode in ("redirect", "rewrite", "advise", "off"):
        assert decision(hook(command, mode)) is None, (command, mode)


def test_plain_git_without_git_hosts_gets_no_output() -> None:
    for command in ("git status", "git push", "git clone https://github.com/acme/widget.git"):
        for mode in ("redirect", "rewrite", "advise", "off"):
            assert hook(command, mode) is None


def test_guard_check_without_the_command_text() -> None:
    commands = split(f"git clone https://x:{GIT_TOKEN}@git.rvsta.sh/a/b.git").commands

    found = guard.check(commands)

    assert [violation.what for violation in found] == [
        "it contains a Ravenstash token, which must never be in a command"
    ]


def test_git_subcommand_skips_git_options() -> None:
    commands = split("git -C repo -c a=b --no-pager --git-dir x credential fill").commands
    assert guard.git_subcommand(commands[0]) == ("credential", ["fill"])
    assert guard.git_subcommand(split("git --version").commands[0]) is None
    assert guard.git_subcommand(split("command -v git").commands[0]) is None
    assert guard.git_subcommand(split("ls").commands[0]) is None


# ── setup-git advice ─────────────────────────────────────────────────────────


ADVICE = "Ravenstash: git is not set up to sign in to"


@pytest.mark.parametrize("mode", MODES)
def test_git_host_without_helper_gets_setup_git_advice(mode: str | None) -> None:
    result = hook("git clone https://git.rvsta.sh/acme/widget.git", mode)

    assert decision(result) is None
    text = context(result)
    assert f"{ADVICE} git.rvsta.sh" in text
    assert "`rvs auth setup-git`" in text


def test_advice_names_every_unconfigured_host(isolated: Path) -> None:
    configure_helper(isolated, "https://git.rvsta.sh")

    text = context(
        hook(
            "git clone https://git.rvsta.sh/a/b.git && "
            "git clone http://localhost:6021/c/d.git https://git.ravenstash.com/e/f.git"
        )
    )

    assert f"{ADVICE} git.ravenstash.com and localhost:6021," in text


def test_configured_helper_gets_no_advice(isolated: Path) -> None:
    configure_helper(isolated, "https://git.rvsta.sh")

    for mode in ("redirect", "advise", "off"):
        assert hook("git clone https://git.rvsta.sh/acme/widget.git", mode) is None


def test_repository_entry_that_clears_the_helper_gets_advice(isolated: Path, tmp_path) -> None:
    configure_helper(isolated, "https://git.rvsta.sh")
    repository = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repository)], check=True, env=dict(os.environ))
    subprocess.run(
        ["git", "-C", str(repository), "config", "credential.helper", ""],
        check=True,
        env=dict(os.environ),
    )

    assert hook("git fetch https://git.rvsta.sh/a/b.git", cwd=str(tmp_path)) is None
    assert ADVICE in context(hook("git fetch https://git.rvsta.sh/a/b.git", cwd=str(repository)))


@pytest.mark.parametrize(
    "command",
    [
        "git clone git@git.rvsta.sh:acme/widget.git",
        "curl https://git.rvsta.sh/acme/widget.git/info/refs",
        "git clone https://git.rvsta.sh.example.test/a/b.git",
        "echo https://git.rvsta.sh/a/b.git",
    ],
)
def test_no_advice_without_an_https_git_command(command: str) -> None:
    assert hook(command, "advise") is None


def test_no_advice_without_git(monkeypatch) -> None:
    monkeypatch.setattr(credential_config, "find_program", lambda name: None)

    assert hook("git clone https://git.rvsta.sh/a/b.git") is None


def test_advice_joins_install_routing() -> None:
    command = "git clone https://git.rvsta.sh/a/b.git && cd b && npm ci"

    denied = hook(command, "redirect")
    assert decision(denied) == "deny"
    assert "rvs npm ci" in reason(denied)
    assert ADVICE in reason(denied)

    advised = context(hook(command, "advise"))
    assert "rvs npm ci" in advised
    assert ADVICE in advised


def test_advice_reads_no_network_or_credentials(monkeypatch) -> None:
    import socket

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the hook must not do this")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)

    assert ADVICE in context(hook("git clone https://git.rvsta.sh/a/b.git"))


# ── known Git hosts ──────────────────────────────────────────────────────────


def test_known_git_hosts_include_every_profile() -> None:
    assert hostconfig.known_git_host_origins() == (
        "https://git.rvsta.sh",
        "https://git.ravenstash.com",
        "http://localhost:6021",
        "http://localhost:6022",
    )


@pytest.mark.parametrize(
    "content",
    [
        "not toml [",
        'profiles = "x"\n',
        '[profiles]\nbroken = "x"\n',
        '[profiles.a]\ncode = "x"\n',
        '[profiles.a.code]\ngit_hosts = "x"\n',
        '[profiles.a.code.git_hosts]\ninternal = "ftp://x"\nglobal = 3\n',
    ],
)
def test_known_git_hosts_ignore_malformed_configuration(
    tmp_path: Path, monkeypatch, content: str
) -> None:
    (tmp_path / "rvs-home" / "config.toml").write_text(content, encoding="utf-8")

    assert hostconfig.known_git_host_origins() == hostconfig.DEFAULT_GIT_HOSTS
