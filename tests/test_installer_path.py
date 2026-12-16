"""The shell installer's PATH entry for a user installation.

A user installation links its commands into ``~/.local/bin``, which a new macOS
account does not have on ``PATH``. The installer adds that directory to the
login shell's startup file, once, in a marked block. These tests run the
installer's own shell functions with a stubbed ``uname`` and a temporary home.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


INSTALLER = Path(__file__).parents[1] / "packaging" / "install.sh"
BEGIN = "# >>> Ravenstash CLI installer >>>"
END = "# <<< Ravenstash CLI installer <<<"

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="the Linux and macOS installer is POSIX-only",
)


def _function(name: str) -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group(0)


def _add(
    home: Path, bin_directory: str, *, system: str = "Darwin", shell: str = "/bin/zsh"
) -> subprocess.CompletedProcess[str]:
    script = "\n".join(
        [
            "set -euo pipefail",
            "package_name=ravenstash-cli",
            f"uname() {{ printf '%s\\n' {system}; }}",
            _function("shell_startup_file"),
            _function("path_directory_expression"),
            _function("add_bin_directory_to_path"),
            'add_bin_directory_to_path "$1"',
        ]
    )
    environment = {"HOME": str(home), "SHELL": shell, "PATH": os.environ["PATH"]}
    return subprocess.run(
        ["bash", "-c", script, "bash", bin_directory],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )


@pytest.mark.parametrize(
    ("system", "shell", "startup_file"),
    [
        ("Darwin", "/bin/zsh", ".zprofile"),
        ("Darwin", "/bin/bash", ".bash_profile"),
        ("Linux", "/usr/bin/zsh", ".zshrc"),
        ("Linux", "/bin/bash", ".bashrc"),
        ("Linux", "/usr/bin/fish", ".config/fish/conf.d/ravenstash-cli.fish"),
        ("Darwin", "/opt/homebrew/bin/fish", ".config/fish/conf.d/ravenstash-cli.fish"),
        ("Linux", "/bin/dash", ".profile"),
        ("Darwin", "", ".profile"),
    ],
)
def test_uses_the_login_shells_startup_file(
    tmp_path: Path, system: str, shell: str, startup_file: str
) -> None:
    result = _add(tmp_path, f"{tmp_path}/.local/bin", system=system, shell=shell)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"added {tmp_path / startup_file}\n"
    content = (tmp_path / startup_file).read_text(encoding="utf-8")
    assert content.startswith(f"{BEGIN}\n")
    assert content.endswith(f"{END}\n")
    assert "$HOME/.local/bin" in content
    assert str(tmp_path) not in content


def test_adds_the_block_once_after_existing_content(tmp_path: Path) -> None:
    profile = tmp_path / ".zprofile"
    profile.write_text("export EDITOR=vim", encoding="utf-8")

    first = _add(tmp_path, f"{tmp_path}/.local/bin")
    second = _add(tmp_path, f"{tmp_path}/.local/bin")

    assert first.stdout == f"added {profile}\n"
    assert second.stdout == f"present {profile}\n"

    content = profile.read_text(encoding="utf-8")
    assert content.startswith(f"export EDITOR=vim\n\n{BEGIN}\n")
    assert content.count(BEGIN) == 1


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_startup_block_puts_the_directory_on_path_once(tmp_path: Path, shell: str) -> None:
    # Resolve the shell here: the subprocess gets a minimal PATH, which a Nix
    # build sandbox does not serve bash from.
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    strange = tmp_path / 'odd "dir" $x `y`'
    strange.mkdir()
    result = _add(tmp_path, str(strange), system="Linux", shell="/bin/sh")
    assert result.returncode == 0, result.stderr

    profile = tmp_path / ".profile"
    sourced = subprocess.run(
        [executable, "-c", f'. "{profile}"; . "{profile}"; printf "%s" "$PATH"'],
        capture_output=True,
        text=True,
        check=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    entries = sourced.stdout.split(":")

    assert entries[0] == str(strange)
    assert entries.count(str(strange)) == 1


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root can write any file")
def test_leaves_an_unwritable_startup_file_alone(tmp_path: Path) -> None:
    profile = tmp_path / ".zprofile"
    profile.write_text("# managed elsewhere\n", encoding="utf-8")
    profile.chmod(0o444)

    result = _add(tmp_path, f"{tmp_path}/.local/bin")

    assert result.returncode != 0
    assert result.stdout == ""
    assert profile.read_text(encoding="utf-8") == "# managed elsewhere\n"


def test_only_a_user_installation_changes_startup_files() -> None:
    portable = _function("install_portable_archive")

    assert 'if [[ ":${caller_path}:" != *":${bin_directory}:"* ]]; then' in portable
    assert '"${RVS_INSTALL_SCOPE:-user}" == "user"' in portable
    assert '"${RVS_INSTALL_NO_MODIFY_PATH:-0}" != "1"' in portable


def test_path_instructions_come_last_and_only_when_needed() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    ending = source[source.rindex("print_success_banner\n") :]

    # Nothing about PATH when the caller's PATH already has the bin directory.
    assert ending.index('if [[ -n "$path_export" ]]; then') < ending.index(
        'say "next: rvs auth login"'
    )
    assert 'say "to use rvs in this terminal, first run:"' in ending
    assert 'say "then: rvs auth login"' in ending
    assert "say" not in _function("add_bin_directory_to_path")


def test_export_line_keeps_home_symbolic_and_quotes_the_rest(tmp_path: Path) -> None:
    script = "\n".join(
        [
            "set -euo pipefail",
            _function("path_directory_expression"),
            'path_directory_expression "$1"',
        ]
    )
    for directory, expected in (
        (f"{tmp_path}/.local/bin", "$HOME/.local/bin"),
        ('/opt/odd "dir" $x', '/opt/odd \\"dir\\" \\$x'),
    ):
        result = subprocess.run(
            ["bash", "-c", script, "bash", directory],
            capture_output=True,
            text=True,
            check=True,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        )
        assert result.stdout == f"{expected}\n"
