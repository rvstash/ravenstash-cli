"""``--jq EXPRESSION`` on every ``rvs code`` command that has ``--json FIELDS``."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import git_repository, page
from rvs.cli import app as rvs_app
from rvs.code import jqfilter
from rvs.code.errors import CodeError, UsageError


if TYPE_CHECKING:
    from code_support import CodeEnv


REPOS = "/v0/code/repositories"


def _list(code_env: CodeEnv, *repositories: dict[str, Any]) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 30, "state": "active"},
        json=page(list(repositories) or [git_repository()]),
    )


def _two(code_env: CodeEnv) -> None:
    _list(
        code_env,
        git_repository(),
        git_repository(name="gadget", ref="cr_8kq2m9xd", description=None),
    )


def test_jq_prints_strings_raw_one_per_line(code_env: CodeEnv) -> None:
    _two(code_env)

    result = code_env.invoke(
        "repo", "list", "--no-archived", "--json", "name,description", "--jq", ".[].name"
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "widget\ngadget\n"


def test_jq_short_form_null_numbers_booleans_and_objects(code_env: CodeEnv) -> None:
    _two(code_env)

    result = code_env.invoke(
        "repo",
        "list",
        "--no-archived",
        "--json",
        "name,description,isPrivate",
        "-q",
        ".[1].description, .[0].isPrivate, length, {name: .[0].name}, [.[].name]",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "",
        "true",
        "2",
        '{"name":"widget"}',
        '["widget","gadget"]',
    ]


def test_jq_filters_root_json_output(code_env: CodeEnv) -> None:
    _list(code_env)

    result = code_env.invoke(
        "repo", "list", "--no-archived", "--jq", ".[0].nameWithOwner", root_json=True
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "acme/widget\n"


def test_jq_needs_json_fields_before_any_request(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "list", "--jq", ".[].name")

    assert result.exit_code == 2
    assert "Pass --json FIELDS with --jq." in result.stderr
    assert code_env.requests() == []


def test_jq_with_a_bare_json_lists_the_fields(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "list", "--json", "--jq", ".")

    assert result.exit_code == 2
    assert "Specify one or more comma-separated fields for `--json`:" in result.stderr


def test_jq_syntax_error_is_a_usage_error_before_any_request(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "list", "--json", "name", "--jq", ".[")

    assert result.exit_code == 2
    assert "Invalid --jq expression: syntax error" in result.stderr
    assert "compile error" not in result.stderr
    assert code_env.requests() == []


def test_jq_syntax_error_under_root_json_is_one_envelope(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "list", "--jq", "nosuchfunction", root_json=True)

    assert result.exit_code == 2
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "UsageInvalid"
    assert envelope["message"].startswith("Invalid --jq expression: nosuchfunction/0")


def test_jq_runtime_error_exits_1(code_env: CodeEnv) -> None:
    _list(code_env)

    result = code_env.invoke(
        "repo", "list", "--no-archived", "--json", "name", "--jq", ".[0].name | error"
    )

    assert result.exit_code == 1
    assert "jq: widget" in result.stderr
    assert result.stdout == ""


def test_jq_runtime_error_code(code_env: CodeEnv) -> None:
    _list(code_env)

    result = code_env.invoke(
        "repo", "list", "--no-archived", "--json", "name", "--jq", ".[0] + 1", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "JqFailed"
    assert "cannot be added" in envelope["message"]


def test_jq_is_in_the_help(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "view", "--help")

    assert result.exit_code == 0
    assert "--jq" in result.stdout
    assert "EXPRESSION" in result.stdout


def test_every_command_with_json_fields_takes_jq() -> None:
    from typer.core import TyperGroup
    from typer.main import get_command

    found: list[tuple[str, Any]] = []

    def walk(command: Any, path: str) -> None:
        if isinstance(command, TyperGroup):
            context = command.make_context(path, [], resilient_parsing=True)
            for name in command.list_commands(context):
                walk(command.get_command(context, name), f"{path} {name}")
        else:
            found.append((path, command))

    walk(get_command(rvs_app), "rvs")

    with_fields = 0
    for path, command in found:
        options = {opt: param for param in command.params for opt in param.opts}
        json_option = options.get("--json")
        takes_fields = json_option is not None and not getattr(json_option, "is_flag", False)
        if takes_fields:
            with_fields += 1
            assert "--jq" in options, path
            assert [*options["--jq"].opts] == ["--jq", "-q"], path
            # Right after --json in the help.
            names = [param.name for param in command.params]
            assert names.index(options["--jq"].name) == names.index(json_option.name) + 1
        elif path != "rvs code api":
            # `code api` filters the response itself, without --json.
            assert "--jq" not in options, path
    assert with_fields >= 20


@pytest.mark.parametrize(
    ("value", "indent", "expected"),
    [
        (None, None, ""),
        ("text", None, "text"),
        ("", None, ""),
        (True, None, "true"),
        (False, 2, "false"),
        (0, None, "0"),
        (12, None, "12"),
        (3.0, None, "3"),
        (0.1, None, "0.1"),
        (1e21, None, "1000000000000000000000"),
        (1.5e-7, None, "0.00000015"),
        ({"a": [1, "é"]}, None, '{"a":[1,"é"]}'),
        ({"a": [1]}, 2, '{\n  "a": [\n    1\n  ]\n}'),
        ([], 2, "[]"),
    ],
)
def test_results_print_as_gh_prints_them(value: Any, indent: int | None, expected: str) -> None:
    assert jqfilter.format_result(value, indent=indent) == expected


def test_compile_refuses_an_empty_expression() -> None:
    with pytest.raises(UsageError, match="Pass a jq expression to --jq"):
        jqfilter.compile_expression("  ")


def test_compile_keeps_the_caret_lines() -> None:
    with pytest.raises(UsageError) as invalid:
        jqfilter.compile_expression(".[")

    assert invalid.value.message.startswith("Invalid --jq expression: syntax error")
    assert [line.strip() for line in invalid.value.lines] == [".[", "^"]


def test_results_reads_values_that_json_cannot_encode() -> None:
    program = jqfilter.compile_expression(".when")

    class Stamp:
        def __str__(self) -> str:
            return "2026-12-19"

    assert jqfilter.results(program, {"when": Stamp()}) == ["2026-12-19"]


def test_results_error_is_jq_failed() -> None:
    program = jqfilter.compile_expression(".a")

    with pytest.raises(CodeError) as failed:
        jqfilter.results(program, [1])

    assert failed.value.code == "JqFailed"
    assert failed.value.exit_code == 1
    assert failed.value.message.startswith("jq: Cannot index array")


def test_emit_without_an_active_program_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert jqfilter.emit({"a": 1}) is False

    with jqfilter.active(jqfilter.compile_expression(".a")):
        assert jqfilter.emit({"a": 1}) is True

    assert jqfilter.emit({"a": 1}) is False
    assert capsys.readouterr().out == "1\n"


def test_results_keep_tabs_and_a_terminal_gets_no_control_characters(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    program = jqfilter.compile_expression(".[]")
    jqfilter.print_results(program, ["a\tb", "c\x1b[2Jd"])
    assert capsys.readouterr().out == "a\tb\nc\x1b[2Jd\n"

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    jqfilter.print_results(program, ["a\tb", "c\x1b[2Jd"])
    assert capsys.readouterr().out == "a\tb\nc�[2Jd\n"
