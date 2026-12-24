"""`rvs auth setup-git` and the reading of git's credential helper configuration."""

import json
import os
import re
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING

import pytest
from code_support import CODE_META, GLOBAL_HOST, INTERNAL_HOST, CodeEnv, needs_git
from rvs import config as cfg_mod
from rvs import output
from rvs.auth import commands as auth_commands
from rvs.cli import app
from rvs.code import credential_config, gitlocal, setup_git
from rvs.identity import CHANNELS
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()
# A Windows installation has rvs.exe and git-credential-rvs.exe.
# setup-git reads and writes git's configuration with git itself.
pytestmark = needs_git
EXE = ".exe" if os.name == "nt" else ""
DEV_META = {
    **CODE_META,
    "git_hosts": {"internal": "http://localhost:6021", "global": "http://localhost:6022"},
}


@pytest.fixture
def install(code_env: CodeEnv, monkeypatch) -> Path:
    """An installed rvs with its launchers, outside any temporary directory."""
    bin_dir = code_env.tmp_path / "install" / "bin"
    bin_dir.mkdir(parents=True)
    for name in (f"rvs{EXE}", f"git-credential-rvs{EXE}"):
        launcher = bin_dir / name
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setattr(setup_git, "running_program", lambda: str(bin_dir / f"rvs{EXE}"))
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: [])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return bin_dir / f"git-credential-rvs{EXE}"


def invoke(*args: str, root_json: bool = False):
    argv = ["--json"] if root_json else []
    result = runner.invoke(app, [*argv, "auth", "setup-git", *args])
    output.set_json(False)
    return result


def git_config(*args: str, cwd: Path | None = None) -> str:
    completed = subprocess.run(
        ["git", "config", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env=dict(os.environ),
    )
    return completed.stdout


def credential_entries() -> list[str]:
    """Every ``credential.*`` entry of the global file, in order."""
    listing = git_config("--global", "--get-regexp", r"^credential\.")
    return listing.splitlines()


def helper_value(launcher: Path) -> str:
    """The helper entry that runs *launcher*: forward slashes on Windows too."""
    return f"!'{launcher.as_posix()}'"


def own_entries(base_url: str, launcher: Path, profile: str | None = None) -> list[str]:
    helper = helper_value(launcher) + (f" --profile {profile}" if profile else "")
    return [
        f"credential.{base_url}.helper ",
        f"credential.{base_url}.helper {helper}",
        f"credential.{base_url}.usehttppath true",
    ]


def add_profile(name: str, code_meta: dict | None = DEV_META, *, default: str | None = None):
    cfg = cfg_mod.load()
    cfg.profiles[name] = cfg_mod.ProfileConfig(
        api_url="https://api.other.test",
        code=cfg_mod.parse_code_endpoints(code_meta, profile_name=name) if code_meta else None,
    )
    if default is not None:
        cfg.default_profile = default
    cfg_mod.save(cfg)


# ── Writing the entries ──────────────────────────────────────────────────────


def test_setup_git_writes_three_entries_per_git_host(code_env: CodeEnv, install: Path) -> None:
    before = code_env.git_config.read_text(encoding="utf-8")

    result = invoke()

    assert result.exit_code == 0, result.output
    assert "Configured git for git.rvsta.sh and git.ravenstash.com." in result.stdout
    assert credential_entries() == [
        *own_entries(INTERNAL_HOST, install),
        *own_entries(GLOBAL_HOST, install),
    ]
    text = code_env.git_config.read_text(encoding="utf-8")
    assert text.startswith(before)
    assert 'ravenstash.com"' not in text.replace("git.ravenstash.com", "")


def test_setup_git_rerun_replaces_exactly_its_entries(code_env: CodeEnv, install: Path) -> None:
    git_config("--global", "--add", f"credential.{INTERNAL_HOST}.helper", "osxkeychain")
    git_config("--global", "credential.helper", "store")
    assert invoke().exit_code == 0
    first = credential_entries()

    result = invoke()

    assert result.exit_code == 0, result.output
    assert credential_entries() == first
    assert f"credential.{INTERNAL_HOST}.helper osxkeychain" in first
    assert "credential.helper store" in first
    assert first.count(f"credential.{INTERNAL_HOST}.usehttppath true") == 1


def test_setup_git_rerun_replaces_an_older_launcher_path(code_env: CodeEnv, install: Path) -> None:
    git_config("--global", "--add", f"credential.{INTERNAL_HOST}.helper", "")
    git_config(
        "--global", "--add", f"credential.{INTERNAL_HOST}.helper", "!'/old/git-credential-rvs'"
    )

    assert invoke("--host", "git.rvsta.sh").exit_code == 0

    assert credential_entries() == own_entries(INTERNAL_HOST, install)


def test_unset_removes_exactly_the_entries(code_env: CodeEnv, install: Path) -> None:
    git_config("--global", "--add", f"credential.{INTERNAL_HOST}.helper", "osxkeychain")
    git_config("--global", f"credential.{GLOBAL_HOST}.username", "ann")
    assert invoke().exit_code == 0

    result = invoke("--unset")

    assert result.exit_code == 0, result.output
    assert "Removed the rvs credential helper for git.rvsta.sh and git.ravenstash.com." in (
        result.stdout
    )
    assert credential_entries() == [
        f"credential.{INTERNAL_HOST}.helper osxkeychain",
        f"credential.{GLOBAL_HOST}.username ann",
    ]
    assert "[user]" in code_env.git_config.read_text(encoding="utf-8")
    # Nothing left to remove is not an error.
    assert invoke("--unset").exit_code == 0


def test_unset_and_rerun_keep_another_channels_helper(code_env: CodeEnv, install: Path) -> None:
    other = "!'/opt/insiders/bin/git-credential-rvs-insiders'"
    assert credential_config.HELPER_NAME == "git-credential-rvs"
    git_config("--global", "--add", f"credential.{INTERNAL_HOST}.helper", other)

    assert invoke("--host", "git.rvsta.sh").exit_code == 0
    assert f"credential.{INTERNAL_HOST}.helper {other}" in credential_entries()
    assert invoke("--unset").exit_code == 0

    assert credential_entries() == [f"credential.{INTERNAL_HOST}.helper {other}"]


def test_unset_keeps_a_use_http_path_set_to_another_value(code_env: CodeEnv, install: Path) -> None:
    git_config("--global", f"credential.{INTERNAL_HOST}.useHttpPath", "false")

    assert invoke("--unset").exit_code == 0

    assert credential_entries() == [f"credential.{INTERNAL_HOST}.usehttppath false"]


def test_unset_needs_no_installed_launcher(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setattr(setup_git, "running_program", lambda: None)
    monkeypatch.setattr(setup_git, "launcher_candidates", lambda program, windows=None: [])

    assert invoke("--unset").exit_code == 0


# ── Hosts ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "host", ["git.ravenstash.com", "https://git.ravenstash.com/", "GIT.RAVENSTASH.COM"]
)
def test_host_limits_the_git_hosts(code_env: CodeEnv, install: Path, host: str) -> None:
    result = invoke("--host", host)

    assert result.exit_code == 0, result.output
    assert "Configured git for git.ravenstash.com." in result.stdout
    assert credential_entries() == own_entries(GLOBAL_HOST, install)


def test_hostname_is_an_alias_and_repeats(code_env: CodeEnv, install: Path) -> None:
    result = invoke("--hostname", "git.rvsta.sh", "--host", "git.rvsta.sh")

    assert result.exit_code == 0, result.output
    assert credential_entries() == own_entries(INTERNAL_HOST, install)


@pytest.mark.parametrize(
    "host", ["ravenstash.com", "app.ravenstash.com", "http://git.rvsta.sh", "github.com"]
)
def test_other_hosts_are_refused(code_env: CodeEnv, install: Path, host: str) -> None:
    result = invoke("--host", host)

    assert result.exit_code == 2
    assert f"{host} is not a Git host of profile 'default'." in result.stderr
    assert "Its Git hosts are git.rvsta.sh and git.ravenstash.com." in result.stderr
    assert credential_entries() == []


def test_refused_host_in_json(code_env: CodeEnv, install: Path) -> None:
    result = invoke("--host", "ravenstash.com", "--json")

    assert result.exit_code == 2
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "UnknownGitHost"
    assert envelope["details"] == {
        "host": "ravenstash.com",
        "git_hosts": [INTERNAL_HOST, GLOBAL_HOST],
    }


def test_discovered_http_hosts_with_ports(code_env: CodeEnv, install: Path) -> None:
    code_env.write_profile(code_meta=DEV_META)

    result = invoke("--host", "localhost:6022")

    assert result.exit_code == 0, result.output
    assert "Configured git for localhost:6022." in result.stdout
    assert credential_entries() == own_entries("http://localhost:6022", install)
    assert setup_git.select_hosts(["localhost"], ["http://localhost:6021"], "p") == [
        "http://localhost:6021"
    ]
    with pytest.raises(setup_git.UsageError):
        setup_git.select_hosts(
            ["localhost"], ["http://localhost:6021", "http://localhost:6022"], "p"
        )


def test_profile_without_global_git_host(code_env: CodeEnv, install: Path) -> None:
    code_env.write_profile(
        code_meta={**CODE_META, "git_hosts": {"internal": INTERNAL_HOST, "global": None}}
    )

    result = invoke()

    assert result.exit_code == 0, result.output
    assert "Configured git for git.rvsta.sh." in result.stdout
    assert credential_entries() == own_entries(INTERNAL_HOST, install)


# ── Profiles ─────────────────────────────────────────────────────────────────


def test_non_default_profile_is_named_in_the_helper(code_env: CodeEnv, install: Path) -> None:
    add_profile("staging")

    result = invoke("--profile", "staging")

    assert result.exit_code == 0, result.output
    assert "Configured git for localhost:6021 and localhost:6022." in result.stdout
    assert credential_entries() == [
        *own_entries("http://localhost:6021", install, "staging"),
        *own_entries("http://localhost:6022", install, "staging"),
    ]


def test_selected_profile_from_the_environment(
    code_env: CodeEnv, install: Path, monkeypatch
) -> None:
    add_profile("staging")
    monkeypatch.setenv("RVS_PROFILE", "staging")

    assert invoke("-p", "staging", "--host", "localhost:6021").exit_code == 0
    assert invoke("--host", "localhost:6022").exit_code == 0

    assert credential_entries() == [
        *own_entries("http://localhost:6021", install, "staging"),
        *own_entries("http://localhost:6022", install, "staging"),
    ]


def test_the_default_profile_needs_no_flag(code_env: CodeEnv, install: Path) -> None:
    add_profile("work", default="work")

    assert invoke("--profile", "work", "--host", "localhost:6021").exit_code == 0

    assert credential_entries() == own_entries("http://localhost:6021", install)


def test_profile_names_are_quoted_for_the_shell(code_env: CodeEnv, install: Path) -> None:
    add_profile("ann's work")

    assert invoke("-p", "ann's work", "--host", "localhost:6021").exit_code == 0

    helper = git_config("--global", "--get-all", "credential.http://localhost:6021.helper")
    assert helper.splitlines()[-1] == f"{helper_value(install)} --profile 'ann'\\''s work'"


def test_needs_no_sign_in_or_saved_profile(code_env: CodeEnv, install: Path) -> None:
    cfg_mod.CONFIG_FILE.unlink()

    result = invoke()

    assert result.exit_code == 0, result.output
    assert credential_entries() == [
        *own_entries(INTERNAL_HOST, install),
        *own_entries(GLOBAL_HOST, install),
    ]
    assert code_env.requests() == []


def test_unsaved_named_profile_uses_the_production_git_hosts(
    code_env: CodeEnv, install: Path
) -> None:
    result = invoke("-p", "later", "--host", "git.rvsta.sh")

    assert result.exit_code == 0, result.output
    assert credential_entries() == own_entries(INTERNAL_HOST, install, "later")


# ── Helper command and quoting ───────────────────────────────────────────────


def test_helper_command_quotes_posix_paths() -> None:
    assert setup_git.helper_command("/usr/local/bin/git-credential-rvs", None, windows=False) == (
        "!'/usr/local/bin/git-credential-rvs'"
    )
    assert setup_git.helper_command("/home/o'neil/bin/git-credential-rvs", "ci", windows=False) == (
        "!'/home/o'\\''neil/bin/git-credential-rvs' --profile ci"
    )


def test_helper_command_uses_forward_slashes_on_windows() -> None:
    launcher = r"C:\Users\Ann O'Neil\AppData\Local\Programs\Ravenstash\git-credential-rvs.exe"

    assert setup_git.helper_command(launcher, None, windows=True) == (
        "!'C:/Users/Ann O'\\''Neil/AppData/Local/Programs/Ravenstash/git-credential-rvs.exe'"
    )
    assert setup_git.helper_command(r"D:\rvs\git-credential-rvs.exe", "work", windows=True) == (
        "!'D:/rvs/git-credential-rvs.exe' --profile work"
    )


def test_helper_command_runs_in_the_shell_git_uses(tmp_path: Path) -> None:
    launcher = tmp_path / "it's here" / "git-credential-rvs"
    launcher.parent.mkdir()
    launcher.write_text('#!/bin/sh\nprintf "%s|" "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    command = setup_git.helper_command(str(launcher), "a b", windows=False)

    completed = subprocess.run(
        ["sh", "-c", f"{command[1:]} get"], capture_output=True, text=True, check=True
    )

    assert completed.stdout == "--profile|a b|get|"


def test_windows_launcher_name(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    program = str(tmp_path / "rvs.exe")

    assert setup_git.launcher_candidates(program, windows=True) == [
        str(tmp_path / "git-credential-rvs.exe")
    ]
    assert setup_git.launcher_candidates(program, windows=False) == [
        str(tmp_path / "git-credential-rvs")
    ]


# ── Locating the launcher ────────────────────────────────────────────────────


def test_running_program_keeps_symlinks(tmp_path: Path, monkeypatch) -> None:
    real = tmp_path / "lib" / "rvs"
    real.parent.mkdir()
    real.write_text("", encoding="utf-8")
    link = tmp_path / "bin" / "rvs"
    link.parent.mkdir()
    link.symlink_to(real)
    monkeypatch.setattr(sys, "argv", [str(link)])

    assert setup_git.running_program() == str(link)


def test_running_program_from_a_relative_path(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rvs").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [os.path.join("bin", "rvs")])

    assert setup_git.running_program() == str(tmp_path / "bin" / "rvs")


def test_running_program_found_on_path(tmp_path: Path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    program = bin_dir / f"rvs{EXE}"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(sys, "argv", ["rvs"])

    found = setup_git.running_program()

    # Windows finds rvs.exe by PATHEXT, whose extensions may be upper case.
    assert found is not None and os.path.normcase(found) == os.path.normcase(program)


def test_running_program_falls_back_to_the_frozen_executable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["rvs"])
    monkeypatch.setattr(sys, "executable", str(tmp_path / "rvs"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert setup_git.running_program() == str(tmp_path / "rvs")

    monkeypatch.setattr(sys, "frozen", False)
    assert setup_git.running_program() is None
    monkeypatch.setattr(sys, "argv", [])
    assert setup_git.running_program() is None


def test_python_module_run_uses_the_environment_scripts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "venv" / "bin" / "python"))

    assert setup_git.launcher_candidates(str(tmp_path / "src" / "rvs" / "__main__.py")) == [
        str(tmp_path / "src" / "rvs" / f"git-credential-rvs{EXE}"),
        str(tmp_path / "venv" / "bin" / f"git-credential-rvs{EXE}"),
    ]


def test_missing_launcher_is_reported(code_env: CodeEnv, install: Path) -> None:
    install.unlink()

    result = invoke("--json")

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "CredentialHelperNotFound"
    assert str(install.parent) in envelope["message"]
    assert "rvs update --apply" in envelope["hint"]
    assert credential_entries() == []


# ── Temporary installations ──────────────────────────────────────────────────


def test_temporary_directory_launcher_is_refused(code_env: CodeEnv, install: Path, monkeypatch):
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: [str(code_env.tmp_path)])

    result = invoke()

    assert result.exit_code == 1
    assert "rvs runs from a temporary directory" in result.stderr
    assert "Install rvs (https://docs.ravenstash.com/cli/overview/)" in result.stderr
    assert credential_entries() == []


@pytest.mark.parametrize(
    ("path", "where"),
    [
        ("/home/ann/.cache/uv/archive-v0/Xa1b/bin/git-credential-rvs", "uvx"),
        ("/home/ann/.cache/uv/builds-v0/.tmpQ/bin/git-credential-rvs", "uvx"),
        ("/Users/ann/Library/Caches/uv/archive-v0/x/bin/git-credential-rvs", "uvx"),
        ("/home/ann/.local/pipx/.cache/0123abcd/bin/git-credential-rvs", "pipx run"),
        ("/home/ann/.cache/pipx/0123abcd/bin/git-credential-rvs", "pipx run"),
        ("/home/ann/.local/bin/git-credential-rvs", None),
        ("/usr/bin/git-credential-rvs", None),
        ("/home/ann/.local/share/pipx/venvs/ravenstash-cli/bin/git-credential-rvs", None),
        ("/home/ann/.local/share/uv/tools/ravenstash-cli/bin/git-credential-rvs", None),
    ],
)
def test_temporary_location(path: str, where: str | None, monkeypatch) -> None:
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: ["/nonexistent-tmp"])

    assert setup_git.temporary_location(path) == where


def test_temporary_location_in_a_custom_uv_cache(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uvcache"))
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: [])

    assert setup_git.temporary_location(str(tmp_path / "uvcache" / "x" / "rvs")) == "uvx"
    assert setup_git.temporary_location(str(tmp_path / "other" / "rvs")) is None


def test_temporary_location_in_the_system_temporary_directory(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: [str(tmp_path)])

    assert setup_git.temporary_location(str(tmp_path / "x" / "rvs")) == "a temporary directory"


def test_default_temporary_directories() -> None:
    assert setup_git._temporary_directories() == [tempfile.gettempdir()]


# ── Warnings ─────────────────────────────────────────────────────────────────


def test_old_git_is_warned_about(code_env: CodeEnv, install: Path, monkeypatch) -> None:
    monkeypatch.setattr(gitlocal, "git_version", lambda: (2, 25, 1))

    result = invoke()

    assert result.exit_code == 0
    assert "git 2.25.1 is older than 2.30.0" in result.stderr

    result = invoke("--json")
    assert json.loads(result.stdout)["warnings"] == [
        "git 2.25.1 is older than 2.30.0, the oldest Git version Ravenstash supports; update Git."
    ]


def test_no_version_warning_without_a_minimum(code_env: CodeEnv, install: Path, monkeypatch):
    code_env.write_profile(code_meta={**CODE_META, "minimum_git_version": None})
    monkeypatch.setattr(gitlocal, "git_version", lambda: (2, 1, 0))

    result = invoke()

    assert result.exit_code == 0
    assert result.stderr == ""


def test_later_repository_helper_is_warned_about(code_env: CodeEnv, install: Path) -> None:
    subprocess.run(["git", "init", "-q", str(code_env.work)], check=True, env=dict(os.environ))
    git_config("credential.helper", "cache", cwd=code_env.work)
    git_config("--add", f"credential.{GLOBAL_HOST}.helper", "", cwd=code_env.work)

    result = invoke("--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["warnings"] == [
        "git also runs the credential helper `cache` (from .git/config) for git.rvsta.sh "
        "after git-credential-rvs, and it could store the Git tokens rvs mints; remove that "
        "entry or limit it to other hosts.",
        "An empty credential helper entry in .git/config comes after the one rvs wrote, so "
        "git does not run git-credential-rvs for git.ravenstash.com in this directory.",
    ]
    human = invoke()
    assert "git also runs the credential helper `cache`" in human.stderr
    assert "Configured git for git.rvsta.sh and git.ravenstash.com." in human.stdout


def test_earlier_helpers_are_cleared_without_warning(code_env: CodeEnv, install: Path) -> None:
    git_config("--global", "credential.helper", "store")

    result = invoke()

    assert result.exit_code == 0
    assert result.stderr == ""


# ── Web addresses ────────────────────────────────────────────────────────────

APP_CODE = "https://app.example.test/code"
WEB_META = {
    **CODE_META,
    "web_git_bases": [
        {"realm": "internal", "base": f"{APP_CODE}/in"},
        {"realm": "global", "base": APP_CODE},
        {"realm": "global", "base": "https://code.example.test"},
    ],
}


def test_setup_git_also_configures_the_web_addresses(code_env: CodeEnv, install: Path) -> None:
    code_env.write_profile(code_meta=WEB_META)

    result = invoke("--json")

    assert result.exit_code == 0, result.output
    # /code covers /code/in: git applies credential.<url> to every address below it.
    assert json.loads(result.stdout)["web_addresses"] == [APP_CODE, "https://code.example.test"]
    assert credential_entries() == [
        *own_entries(INTERNAL_HOST, install),
        *own_entries(GLOBAL_HOST, install),
        *own_entries(APP_CODE, install),
        *own_entries("https://code.example.test", install),
    ]
    # git runs the helper for a web address of a Git repository, with its path.
    for address in (f"{APP_CODE}/in/acme/widget", "https://code.example.test/acme/widget"):
        listed = git_config("--global", "--get-urlmatch", "credential.helper", address)
        assert listed.strip() == helper_value(install)
        assert (
            git_config("--global", "--get-urlmatch", "credential.usehttppath", address).strip()
            == "true"
        )
    assert (
        git_config(
            "--global", "--get-urlmatch", "credential.helper", "https://app.example.test/"
        ).strip()
        == ""
    )

    plain = invoke()
    assert (
        "Configured git for git.rvsta.sh, git.ravenstash.com, app.example.test/code and code.example.test."
        in " ".join(plain.stdout.split())
    )

    removed = invoke("--unset")
    assert removed.exit_code == 0, removed.output
    assert credential_entries() == []


def test_host_leaves_the_web_addresses_alone(code_env: CodeEnv, install: Path) -> None:
    code_env.write_profile(code_meta=WEB_META)

    assert invoke("--host", "git.rvsta.sh").exit_code == 0

    assert credential_entries() == own_entries(INTERNAL_HOST, install)


@pytest.mark.parametrize(
    ("bases", "expected"),
    [
        ([], []),
        (["https://a.test/code/in", "https://a.test/code"], ["https://a.test/code"]),
        (["https://a.test/code/in"], ["https://a.test/code/in"]),
        (
            ["https://a.test/codex", "https://a.test/code"],
            ["https://a.test/codex", "https://a.test/code"],
        ),
        (
            ["https://a.test/code", "https://b.test/code/in"],
            ["https://a.test/code", "https://b.test/code/in"],
        ),
        (["https://a.test", "https://a.test/code"], ["https://a.test"]),
        (["https://a.test/code", "https://a.test/code"], ["https://a.test/code"]),
    ],
)
def test_web_credential_bases_leave_out_covered_ones(bases: list[str], expected: list[str]) -> None:
    assert setup_git.web_credential_bases(bases) == expected


# ── JSON and failures ────────────────────────────────────────────────────────


def test_json_output(code_env: CodeEnv, install: Path) -> None:
    result = invoke("--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "hosts": [INTERNAL_HOST, GLOBAL_HOST],
        "web_addresses": [],
        "helper": helper_value(install),
        "config_file": str(code_env.git_config),
        "profile": "default",
        "unset": False,
        "warnings": [],
    }


def test_root_json_and_unset(code_env: CodeEnv, install: Path) -> None:
    result = invoke("--unset", "--host", "git.rvsta.sh", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "hosts": [INTERNAL_HOST],
        "web_addresses": [],
        "helper": None,
        "config_file": str(code_env.git_config),
        "profile": "default",
        "unset": True,
        "warnings": [],
    }


def test_git_missing(code_env: CodeEnv, install: Path, monkeypatch) -> None:
    monkeypatch.setattr(gitlocal, "find_program", lambda name: None)

    result = invoke()

    assert result.exit_code == 1
    assert "git is not installed or not on PATH." in result.stderr


def test_git_config_failure(code_env: CodeEnv, install: Path, monkeypatch) -> None:
    broken = code_env.tmp_path / "gitconfig-directory"
    broken.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(broken))

    result = invoke("--json")

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "GitFailed"


def test_global_config_file_fallbacks(tmp_path: Path, monkeypatch) -> None:
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    assert setup_git.global_config_file() == str(empty)

    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert setup_git.global_config_file() == str(tmp_path / ".gitconfig")

    (tmp_path / "xdg" / "git").mkdir(parents=True)
    (tmp_path / "xdg" / "git" / "config").write_text("", encoding="utf-8")
    assert setup_git.global_config_file() == str(tmp_path / "xdg" / "git" / "config")


def test_global_config_file_is_named_as_it_is(code_env: CodeEnv, monkeypatch) -> None:
    # `git config --show-origin` quotes such a path, as it quotes every Windows path.
    config = code_env.tmp_path / "hö me" / ".gitconfig"
    config.parent.mkdir()
    config.write_text("[user]\n\tname = Ann\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    assert setup_git.global_config_file() == str(config)


def test_help_lists_setup_git_under_auth() -> None:
    result = runner.invoke(app, ["auth", "--help"])

    assert "setup-git" in result.stdout


# ── git's credential helper configuration ────────────────────────────────────


def entry(key: str, value: str, origin: str = "file:/home/ann/.gitconfig"):
    return credential_config.HelperEntry("global", origin, key, value)


def test_parse_entries() -> None:
    listing = (
        "global\0file:/h/.gitconfig\0credential.https://git.rvsta.sh.helper\n\0"
        "local\0file:.git/config\0credential.helper\ncache --timeout=60\0"
        "command\0command line:\0credential.https://x.helper\nstore\0"
    )

    entries = credential_config.parse_entries(listing)

    assert entries == [
        credential_config.HelperEntry(
            "global", "file:/h/.gitconfig", "credential.https://git.rvsta.sh.helper", ""
        ),
        credential_config.HelperEntry(
            "local", "file:.git/config", "credential.helper", "cache --timeout=60"
        ),
        credential_config.HelperEntry(
            "command", "command line:", "credential.https://x.helper", "store"
        ),
    ]
    assert entries[0].url == "https://git.rvsta.sh"
    assert entries[1].url is None
    assert entries[1].location == ".git/config"
    assert entries[2].location == "command line:"
    assert credential_config.parse_entries("") == []
    assert credential_config.parse_entries("global\0f\0credential.username\nann\0") == []


@pytest.mark.parametrize(
    ("url", "applies"),
    [
        (None, True),
        ("https://git.rvsta.sh", True),
        ("https://git.rvsta.sh/", True),
        ("https://git.rvsta.sh:443", True),
        ("https://GIT.rvsta.sh/in/", True),
        ("https://*.rvsta.sh", True),
        ("https://ann@git.rvsta.sh", True),
        ("https://*.sh", False),
        ("http://git.rvsta.sh", False),
        ("https://git.rvsta.sh:8443", False),
        ("https://rvsta.sh", False),
        ("https://git.rvsta.sh:bad", False),
        ("git.rvsta.sh", False),
    ],
)
def test_url_applies(url: str | None, applies: bool) -> None:
    assert credential_config.url_applies(url, "https://git.rvsta.sh") is applies


def test_url_applies_with_ports() -> None:
    assert credential_config.url_applies("http://localhost:6021", "http://localhost:6021")
    assert not credential_config.url_applies("http://localhost", "http://localhost:6021")
    assert credential_config.url_applies("http://localhost:80", "http://localhost")


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_a_channel_recognizes_only_its_own_helper(channel: str) -> None:
    own = CHANNELS[channel].git_credential_helper
    others = {names.git_credential_helper for names in CHANNELS.values()} - {own}
    pattern = re.compile(credential_config.helper_value_pattern(own))

    for value in (
        f"!'/home/ann/.local/bin/{own}'",
        f"!'/home/ann/.local/bin/{own}' --profile ci",
        f"!'C:/Users/Ann/AppData/Local/Programs/Ravenstash/{own}.exe'",
        f"/usr/local/bin/rvs {own}",
        f"!{own}",
    ):
        assert pattern.search(value), value
    for value in (
        *(f"!'/home/ann/.local/bin/{other}'" for other in others),
        f"!'/home/ann/.local/bin/{own}-old'",
        "osxkeychain",
        "",
    ):
        assert not pattern.search(value), value


def test_the_helper_pattern_takes_only_plain_names() -> None:
    with pytest.raises(ValueError, match="unexpected Git credential helper name"):
        credential_config.helper_value_pattern("git-credential-rvs.*")


def test_effective_helpers_follow_git_order() -> None:
    rvs = entry("credential.https://git.rvsta.sh.helper", "!'/bin/git-credential-rvs'")
    entries = [
        entry("credential.helper", "manager"),
        entry("credential.https://git.rvsta.sh.helper", ""),
        rvs,
        entry("credential.https://other.test.helper", "store"),
        entry("credential.helper", "cache", "file:.git/config"),
    ]

    helpers = credential_config.effective_helpers(entries, "https://git.rvsta.sh")

    assert [item.value for item in helpers] == ["!'/bin/git-credential-rvs'", "cache"]
    assert credential_config.rvs_helper_active(helpers)
    assert [item.value for item in credential_config.helpers_after_rvs(helpers)] == ["cache"]
    assert credential_config.helpers_after_rvs([entry("credential.helper", "store")]) == []
    assert not credential_config.rvs_helper_active(
        credential_config.effective_helpers(
            [*entries, entry("credential.helper", "")], "https://git.rvsta.sh"
        )
    )


def test_helper_entries_without_git(monkeypatch) -> None:
    monkeypatch.setattr(credential_config, "find_program", lambda name: None)

    assert credential_config.helper_entries() is None


def test_helper_entries_when_git_fails(tmp_path: Path, monkeypatch) -> None:
    fake = tmp_path / "git"
    fake.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(credential_config, "find_program", lambda name: str(fake))
    assert credential_config.helper_entries() is None

    def broken(*args, **kwargs):
        raise OSError("no")

    monkeypatch.setattr(credential_config.subprocess, "run", broken)
    assert credential_config.helper_entries() is None


def test_helper_entries_reads_git(code_env: CodeEnv) -> None:
    assert credential_config.helper_entries() == []
    git_config("--global", "credential.helper", "store")

    assert credential_config.helper_entries() == [
        credential_config.HelperEntry(
            "global", f"file:{code_env.git_config}", "credential.helper", "store"
        )
    ]


def test_no_helper_warnings_when_git_config_cannot_be_read(monkeypatch) -> None:
    monkeypatch.setattr(credential_config, "helper_entries", lambda cwd=None: None)

    assert setup_git.helper_warnings([INTERNAL_HOST]) == []


# ── The question after a login ───────────────────────────────────────────────

QUESTION = "Set up git to sign in to git.rvsta.sh and git.ravenstash.com with rvs?"


@pytest.fixture
def login(code_env: CodeEnv, install: Path, monkeypatch):
    """`rvs auth login` whose browser approval already happened, in a terminal by default."""
    monkeypatch.setattr(auth_commands, "perform_device_login", lambda **_kwargs: None)
    monkeypatch.setattr(auth_commands, "_ready_store", lambda _store, _command: None)
    monkeypatch.setattr(
        auth_commands.auth_mod,
        "choose_login_store",
        lambda _profile, _requested=None: auth_commands.auth_mod.LoginStore("keyring"),
    )

    def run(*args: str, answer: str | None = None, terminal: bool = True, root_json: bool = False):
        monkeypatch.setattr(auth_commands, "_interactive_terminal_available", lambda: terminal)
        argv = ["--json"] if root_json else []
        result = runner.invoke(app, [*argv, "auth", "login", *args], input=answer)
        output.set_json(False)
        return result

    return run


@pytest.mark.parametrize("answer", ["\n", "y\n"])
def test_login_offers_to_set_up_git(login, install: Path, answer: str) -> None:
    result = login(answer=answer)

    assert result.exit_code == 0, result.output
    assert QUESTION in result.output
    assert "To undo it, run `rvs auth setup-git --unset`." in result.output
    assert credential_entries() == [
        *own_entries(INTERNAL_HOST, install),
        *own_entries(GLOBAL_HOST, install),
    ]
    # Set up: the next login does not ask again.
    assert QUESTION not in login().output


@pytest.mark.parametrize("answer", ["n\n", ""])
def test_login_leaves_git_unchanged_on_a_no_or_no_answer(login, answer: str) -> None:
    result = login(answer=answer)

    assert result.exit_code == 0, result.output
    assert QUESTION in result.output
    assert "To set it up later, run `rvs auth setup-git`." in result.output
    assert credential_entries() == []


def test_login_does_not_ask_without_a_terminal_or_when_told(login) -> None:
    for result in (login(terminal=False), login("--no-setup-git")):
        assert result.exit_code == 0, result.output
        assert QUESTION not in result.output
    assert credential_entries() == []


def test_login_sets_up_git_without_asking_when_told(login, install: Path) -> None:
    result = login("--setup-git", terminal=False)

    assert result.exit_code == 0, result.output
    assert QUESTION not in result.output
    assert credential_entries()[:3] == own_entries(INTERNAL_HOST, install)


def test_login_told_to_set_up_git_fails_when_it_cannot(login, install: Path) -> None:
    install.unlink()

    result = login("--setup-git", terminal=False)

    assert result.exit_code == 1
    assert "is not installed next to rvs" in result.output


@pytest.mark.parametrize(
    "helper",
    [
        "!'/opt/insiders/bin/git-credential-rvs-insiders'",
        "store --file=/home/ann/ravenstash",
    ],
)
def test_login_respects_a_helper_chosen_for_a_git_host(login, helper: str) -> None:
    git_config("--global", "--add", f"credential.{GLOBAL_HOST}.helper", helper)

    assert QUESTION not in login().output
    assert credential_entries() == [f"credential.{GLOBAL_HOST}.helper {helper}"]


def test_login_asks_beside_helpers_for_other_hosts(login) -> None:
    """gh's own entries, and a helper for every host, are no choice for Ravenstash."""
    gh = "credential.https://github.com.helper"
    git_config("--global", "--add", "credential.helper", "store")
    git_config("--global", "--add", gh, "")
    git_config("--global", "--add", gh, "!/usr/bin/gh auth git-credential")
    before = credential_entries()

    assert QUESTION in login(answer="y\n").output
    entries = credential_config.helper_entries()
    assert entries is not None
    github = credential_config.effective_helpers(entries, "https://github.com")
    assert [entry.value for entry in github] == ["!/usr/bin/gh auth git-credential"]

    assert invoke("--unset").exit_code == 0
    assert credential_entries() == before


def test_login_does_not_ask_who_uses_ssh_or_has_no_git_hosting(login, code_env: CodeEnv) -> None:
    code_env.write_profile(git_protocol="ssh")
    assert QUESTION not in login().output
    code_env.write_profile(code_meta=None)
    assert QUESTION not in login().output
    assert credential_entries() == []


def test_login_does_not_ask_when_the_launcher_is_missing_or_temporary(
    login, install: Path, monkeypatch
) -> None:
    monkeypatch.setattr(setup_git, "_temporary_directories", lambda: [str(install.parent.parent)])
    assert QUESTION not in login().output
    install.unlink()
    assert QUESTION not in login().output


def test_undo_names_a_profile_that_is_not_the_selected_one(login, install: Path) -> None:
    add_profile("dev")

    result = login("--profile", "dev", answer="y\n")

    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "Set up git to sign in to localhost:6021 and localhost:6022 with rvs?" in text
    assert "To undo it, run `rvs auth setup-git --unset --profile dev`." in text
    assert invoke("--unset", "--profile", "dev").exit_code == 0
    assert credential_entries() == []
