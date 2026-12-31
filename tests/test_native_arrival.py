"""A run stops when the tool on PATH does not get the settings, as in a container."""

import os
import sys
from typing import TYPE_CHECKING, Any

import pytest
from rvs.cli import app
from rvs.native import arrival
from rvs.native.adapter import AddressQuestion
from rvs.native.adapters import adapter_for
from rvs.native.common import RegistryRoute
from rvs.runtime import tools
from test_native_commands import _capture_run, _isolate_config, runner


if TYPE_CHECKING:
    from pathlib import Path


TARGET = "https://python.example.test/in/ar_abcdefgh/simple/"
posix_only = pytest.mark.skipif(os.name == "nt", reason="the tool of the test is a shell script")


def _ask(code: str, address: str = TARGET, **env: str) -> None:
    question = AddressQuestion([sys.executable, "-c", code], address, env)
    arrival.require_settings_arrive("uv", question, os.environ, "in/ar_abcdefgh", None)


def _says(text: str) -> str:
    return f"print({text!r})"


@pytest.mark.parametrize(
    "answer",
    [
        TARGET,
        f'  index: "{TARGET}",\r\n  other: 1',
        TARGET.removesuffix("/"),
        TARGET.replace("python.example", "Python.Example"),
        TARGET.replace(".test/", ".test:443/"),
    ],
)
def test_a_tool_that_names_the_target_runs(capsys, answer: str) -> None:
    _ask(_says(answer))

    captured = capsys.readouterr()
    assert captured.out + captured.err == ""


@pytest.mark.parametrize("answer", ["", "https://pypi.org/simple"])
def test_a_tool_that_names_another_address_is_stopped(capsys, answer: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        _ask(_says(answer))

    assert stopped.value.code == 1
    said = " ".join(capsys.readouterr().err.split())
    assert "uv does not get the settings of this run" in said
    assert "would not use in/ar_abcdefgh" in said
    assert "in a container" in said


def test_a_tool_that_cannot_answer_gets_a_warning(capsys, monkeypatch) -> None:
    _ask("raise SystemExit(2)")
    assert "cannot tell whether it reads from" in " ".join(capsys.readouterr().err.split())

    monkeypatch.setattr(arrival, "_TIMEOUT_SECONDS", 0.2)
    _ask("import time; time.sleep(20)")
    assert "cannot tell whether it reads from" in " ".join(capsys.readouterr().err.split())


def test_a_program_that_is_missing_fails_in_the_run_itself(tmp_path, capsys) -> None:
    question = AddressQuestion([str(tmp_path / "missing")], TARGET)
    arrival.require_settings_arrive("uv", question, os.environ, "in/ar_abcdefgh", None)

    assert capsys.readouterr().err == ""


def test_the_variables_of_the_question_reach_the_tool() -> None:
    _ask("import os; print(os.environ['ANSWER'])", ANSWER=TARGET)


@pytest.mark.parametrize("tool", ["uv", "pnpm", "go", "composer", "python"])
def test_a_tool_that_reads_its_address_from_variables_is_asked(tool: str, tmp_path) -> None:
    adapter = adapter_for(tool)  # type: ignore[arg-type]
    route = RegistryRoute(
        adapter.kind, "https://read.example.test", None, "in/ar_abcdefgh", "rvs_slt" + "A" * 43
    )
    env = {"PATH": "", "NETRC": str(tmp_path / "netrc"), "COMPOSER_HOME": str(tmp_path)}
    command = [str(tmp_path / tool)]
    adapter.inject([*command, "install"], 1, env, route, tmp_path, isolate=False)

    question = adapter.address_question(command, env, route)

    assert question is not None
    assert question.command[0] == command[0]
    assert question.address.startswith("https://read.example.test/in/ar_abcdefgh")


def test_composer_is_asked_in_a_home_directory_of_its_own(tmp_path) -> None:
    # `composer config` creates files, and those of the run's directory link to the person's.
    own = tmp_path / "own"
    own.mkdir()
    env = {"COMPOSER_HOME": str(own)}
    adapter = adapter_for("composer")
    route = RegistryRoute(
        "composer", "https://read.example.test", None, "in/ar_abcdefgh", "rvs_slt" + "A" * 43
    )
    run = tmp_path / "run"
    run.mkdir()
    adapter.inject(["composer", "update"], 1, env, route, run, isolate=False)

    question = adapter.address_question(["composer"], env, route)

    assert question is not None
    for name in ("COMPOSER_HOME", "COMPOSER_CACHE_DIR"):
        assert question.env[name].startswith(str(run))
        assert question.env[name] != env["COMPOSER_HOME"]
    home = run / "composer-question"
    assert [path.name for path in home.iterdir()] == ["config.json"]
    assert question.address in (home / "config.json").read_text(encoding="utf-8")


@posix_only
@pytest.mark.parametrize("arrives", [True, False])
def test_no_package_is_fetched_when_the_settings_stay_outside(
    monkeypatch: Any, tmp_path: Path, arrives: bool
) -> None:
    _isolate_config(monkeypatch, tmp_path)
    program = tmp_path / "uv"
    # As `docker run IMAGE uv "$@"`, which hands on no variable.
    clean = "" if arrives else "env -i "
    program.write_text(
        f"#!/bin/sh\nexec {clean}/bin/sh -c 'echo \"index: $UV_DEFAULT_INDEX\"'\n",
        encoding="utf-8",
    )
    program.chmod(0o700)
    monkeypatch.setattr(tools, "require", lambda name, *, install_kind: str(program))
    calls: list[dict[str, Any]] = []
    _capture_run(monkeypatch, calls)

    result = runner.invoke(app, ["uv", "sync"])

    assert len(calls) == (1 if arrives else 0), result.output
    assert result.exit_code == (0 if arrives else 1)
    assert ("does not get the settings" in " ".join(result.output.split())) is not arrives
