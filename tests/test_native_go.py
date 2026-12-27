"""`rvs go`: what the go command gets for one run."""

import json
import netrc
import os
from typing import TYPE_CHECKING

import pytest
from rvs.native import go as go_module
from rvs.native.common import RegistryRoute
from rvs.native.go import Go


if TYPE_CHECKING:
    from pathlib import Path


READ = "https://go.example.test"
TOKEN = "rvs_slt" + "A" * 43


@pytest.fixture
def program(monkeypatch, tmp_path) -> Path:
    """A go command that only prints the settings which a test wrote for it."""
    file = tmp_path / "go"
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    file.write_text(
        f'#!/bin/sh\n[ "$1 $2 $GOTOOLCHAIN" = "env -json local" ] && cat "{settings}"\n',
        encoding="utf-8",
    )
    file.chmod(0o700)
    monkeypatch.setattr(go_module.tools, "require", lambda name, *, install_kind: str(file))
    return file


def _settings(program: Path, **values: str) -> None:
    (program.parent / "settings.json").write_text(json.dumps(values), encoding="utf-8")


def _inject(program: Path, *, isolate: bool = False, **environment: str) -> dict[str, str]:
    env = {"PATH": os.environ["PATH"], "NETRC": str(program.parent / "own-netrc"), **environment}
    temp_dir = program.parent / "run"
    temp_dir.mkdir()
    cmd = [str(program), "get", "corp.example/lib@latest"]
    route = RegistryRoute("go", READ, None, "in/ar_abcdefgh", TOKEN)
    Go().inject(cmd, 1, env, route, temp_dir, isolate=isolate)
    # The arguments of the person stay as they are.
    assert cmd[1:] == ["get", "corp.example/lib@latest"]
    return env


posix_only = pytest.mark.skipif(os.name == "nt", reason="the program of the test is a shell script")


@posix_only
def test_go_reads_from_the_target_alone(program) -> None:
    env = _inject(program, GOPROXY="https://proxy.golang.org,direct", GOPRIVATE="corp.example")

    assert env["GOPROXY"] == f"{READ}/in/ar_abcdefgh"
    # With a saved GOPRIVATE, Go would get these modules from their Git servers.
    assert env["GONOPROXY"] == "none"
    assert env["GOPRIVATE"] == "corp.example"
    assert "GONOSUMDB" not in env
    assert "GOSUMDB" not in env
    assert "GOAUTH" not in env
    assert "GOENV" not in env
    assert netrc.netrc(env["NETRC"]).authenticators("go.example.test") == ("__token__", "", TOKEN)
    assert TOKEN not in json.dumps({key: value for key, value in env.items() if key != "NETRC"})


@posix_only
@pytest.mark.parametrize(
    ("effective", "passed"),
    [
        # Go before 1.24 does not know it, and always reads the file.
        ("", None),
        ("netrc", None),
        ("git /home/dev; netrc", None),
        ("off", "netrc"),
        ("git /home/dev", "netrc;git /home/dev"),
        ("/usr/local/bin/netrc-helper", "netrc;/usr/local/bin/netrc-helper"),
    ],
)
def test_go_reads_the_credential_with_every_goauth(program, effective, passed) -> None:
    _settings(program, GOAUTH=effective)
    assert _inject(program).get("GOAUTH") == passed


@posix_only
def test_an_isolated_run_ignores_saved_settings(program) -> None:
    assert _inject(program, isolate=True)["GOENV"] == "off"


@pytest.mark.parametrize(
    ("argv", "needed"),
    [
        ([], False),
        (["-h"], False),
        (["version"], False),
        (["env", "GOPROXY"], False),
        (["fmt", "./..."], False),
        (["help", "get"], False),
        (["mod", "init", "corp.example/app"], False),
        (["mod", "edit", "-json"], False),
        (["work", "init"], False),
        (["-C", "app", "version"], False),
        (["mod", "tidy"], True),
        (["work", "sync"], True),
        (["-C", "version", "build"], True),
        (["get", "corp.example/lib@latest"], True),
        (["build", "./..."], True),
        (["tool"], True),
        # It prints the help.
        (["mod"], False),
    ],
)
def test_only_a_command_that_may_fetch_needs_a_target(argv: list[str], needed: bool) -> None:
    assert Go().needs_target(argv) is needed


@pytest.mark.parametrize(
    ("argv", "runs"),
    [
        (["run", "."], True),
        (["test", "./..."], True),
        (["-C", "app", "generate"], True),
        (["tool", "stringer"], True),
        (["build", "run"], False),
        (["get", "corp.example/test"], False),
    ],
)
def test_a_command_that_runs_code_gets_the_shortest_credential(argv, runs: bool) -> None:
    assert Go().runs_code(argv) is runs


@posix_only
@pytest.mark.parametrize(
    ("argv", "settings", "hint"),
    [
        (["get", "corp.example/lib"], {"GOSUMDB": "sum.golang.org"}, True),
        (["mod", "tidy"], {"GOSUMDB": "sum.golang.org"}, True),
        (["get", "corp.example/lib"], {"GONOSUMDB": "corp.example/*"}, False),
        (["get", "corp.example/lib"], {"GOPRIVATE": "corp.example"}, False),
        (["get", "corp.example/lib"], {"GOSUMDB": "off"}, False),
        # A failed test is not about checksums.
        (["test", "./..."], {"GOSUMDB": "sum.golang.org"}, False),
        # The go command said nothing about itself.
        (["get", "corp.example/lib"], {}, False),
    ],
)
def test_a_failure_names_the_setting_for_private_modules(
    program, capsys, argv, settings, hint: bool
) -> None:
    _settings(program, **settings)
    Go().after_failure(argv)
    assert ("go env -w GONOSUMDB=" in capsys.readouterr().err) is hint
