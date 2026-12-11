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
