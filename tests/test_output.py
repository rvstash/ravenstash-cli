import json

import pytest
from rvs import output
from rvs.cli import app
from typer.testing import CliRunner


SHORTCODES = "status :ok: with :key: and :smile:"


@pytest.fixture(autouse=True)
def _text_mode():
    output.set_json(False)
    yield
    output.set_json(False)


def test_json_output_keeps_colon_sequences(capsys) -> None:
    output.set_json(True)

    output.value(SHORTCODES)
    output.warn(SHORTCODES)

    captured = capsys.readouterr()
    assert json.loads(captured.out)["value"] == SHORTCODES
    assert json.loads(captured.err)["message"] == SHORTCODES


def test_text_output_keeps_colon_sequences(capsys) -> None:
    output.success(SHORTCODES)
    output.warn(SHORTCODES)

    captured = capsys.readouterr()
    assert SHORTCODES in captured.out
    assert SHORTCODES in " ".join(captured.err.split())


def test_json_error_from_a_command_keeps_colon_sequences() -> None:
    result = CliRunner().invoke(
        app, ["--json", "pip", "--rvs-native-config", ":key:", "install", "demo"]
    )

    assert result.exit_code == 1
    assert json.loads(result.output)["message"].startswith("Unknown --rvs-native-config ':key:'")


def test_a_message_in_a_job_holds_no_command_of_the_runner(capsys, monkeypatch) -> None:
    """Also where a long message wraps, so that a name in it starts a line."""
    message = "Could not read the workflow called ::set-output name=approved::true ##[add-mask]x"
    monkeypatch.setattr(output.err_console, "width", 40)
    output.warn(message)
    assert "\n::set-output" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    output.warn(message)
    shown = capsys.readouterr().err
    output.set_json(True)
    output.warn(message)

    assert "\n: :set-output" in shown and "##[" not in shown
    text = capsys.readouterr().err
    assert "##[" not in text
    assert json.loads(text)["message"] == message


def test_a_message_shows_its_text_in_the_order_it_has(capsys) -> None:
    output.warn("run\u202egnp.exe\u2066x")

    assert "run\ufffdgnp.exe\ufffdx" in capsys.readouterr().err


COLUMNS = ["NAME", "ID", "NOTE"]
ROWS = [["laptop", "nd_1", "[bold]a long note[/bold]"], ["pi", "nd_2", "short"]]


def _printed(capsys, width: int, monkeypatch, *, terminal: bool = True) -> str:
    monkeypatch.setattr(output.console, "_force_terminal", terminal)
    monkeypatch.setattr(output.console, "width", width)
    output.table(COLUMNS, ROWS, optional=("NOTE",))
    return capsys.readouterr().out


def test_a_narrow_terminal_leaves_out_optional_columns(capsys, monkeypatch) -> None:
    printed = _printed(capsys, 24, monkeypatch)

    assert "NOTE" not in printed
    assert "laptop" in printed
    assert "nd_1" in printed


def test_a_wide_terminal_shows_every_column(capsys, monkeypatch) -> None:
    printed = _printed(capsys, 80, monkeypatch)

    assert "NOTE" in printed
    assert "[bold]a long note[/bold]" in printed


def test_a_terminal_too_narrow_for_the_rest_wraps_instead_of_cutting(capsys, monkeypatch) -> None:
    printed = _printed(capsys, 14, monkeypatch)

    assert "…" not in printed
    assert "NOTE" not in printed


def test_redirected_output_keeps_every_column_on_one_line(capsys, monkeypatch) -> None:
    printed = _printed(capsys, 24, monkeypatch, terminal=False)

    row = next(line for line in printed.splitlines() if "laptop" in line)
    assert "nd_1" in row
    assert "[bold]a long note[/bold]" in row


def test_json_output_holds_optional_columns(capsys, monkeypatch) -> None:
    output.set_json(True)

    items = json.loads(_printed(capsys, 24, monkeypatch))["items"]

    assert [item["NOTE"] for item in items] == [row[2] for row in ROWS]
