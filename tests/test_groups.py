"""The command group class every product uses: help without a command, usage errors."""

import json

import pytest
import typer
from rvs import output
from rvs.cli import app as rvs_app
from rvs.groups import ProductGroup
from typer.testing import CliRunner, Result


runner = CliRunner()


def _product(*, rich: bool = True) -> typer.Typer:
    """A product group with a plain Typer group and a command below it."""
    product = typer.Typer(
        name="product",
        cls=ProductGroup,
        help="A product.",
        no_args_is_help=True,
        rich_markup_mode="rich" if rich else None,
    )
    plain = typer.Typer(help="A plain group.", no_args_is_help=True)

    @plain.command("run")
    def _run(name: str) -> None:
        typer.echo(f"ran {name}")

    @plain.command("other")
    def _other() -> None:
        raise typer.BadParameter("not today")

    product.add_typer(plain, name="plain")
    # Typer passes the root's markup mode down to every group.
    root = typer.Typer(rich_markup_mode="rich" if rich else None)

    @root.callback()
    def _root(json_output: bool = typer.Option(False, "--json")) -> None:
        output.set_json(json_output)

    root.add_typer(product, name="product")
    return root


def _invoke(app: typer.Typer, *args: str) -> Result:
    result = runner.invoke(app, list(args))
    output.set_json(False)
    return result


@pytest.mark.parametrize("root_json", [False, True])
@pytest.mark.parametrize("path", [["product"], ["product", "plain"]])
def test_a_group_without_a_command_prints_its_help_and_exits_0(
    path: list[str], root_json: bool
) -> None:
    result = _invoke(_product(), *(["--json"] if root_json else []), *path)

    assert result.exit_code == 0
    assert f"Usage: root {' '.join(path)}" in result.stdout
    assert result.stderr == ""


def test_plain_click_help_is_printed_too() -> None:
    result = _invoke(_product(rich=False), "product")

    assert result.exit_code == 0
    assert "Usage: root product" in result.stdout
    assert "A product." in result.stdout


@pytest.mark.parametrize("path", [["code"], ["code", "repo"], ["ssh-key"], ["gpg-key"]])
def test_code_groups_without_a_command_print_their_help(path: list[str]) -> None:
    result = _invoke(rvs_app, "--json", *path)

    assert result.exit_code == 0
    assert f"Usage: rvs {' '.join(path)}" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize("args", [["product", "--bogus"], ["product", "plain", "bogus"]])
def test_other_usage_errors_still_exit_2(args: list[str]) -> None:
    result = _invoke(_product(), *args)

    assert result.exit_code == 2
    assert "No such" in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["product", "--bogus"], "No such option: --bogus. Run `root product --help` for usage."),
        (
            ["product", "plian"],
            "No such command 'plian'. Did you mean 'plain'? Run `root product --help` for usage.",
        ),
        (
            ["product", "plain", "run"],
            "Missing argument 'name'. Run `root product plain run --help` for usage.",
        ),
        # Click gives a command's own BadParameter the command's context.
        (
            ["product", "plain", "other"],
            "Invalid value: not today. Run `root product plain other --help` for usage.",
        ),
    ],
)
def test_usage_errors_under_root_json_are_one_json_error(args: list[str], message: str) -> None:
    result = _invoke(_product(), "--json", *args)

    assert result.exit_code == 2
    assert json.loads(result.stderr) == {
        "level": "error",
        "message": message,
        "code": "UsageInvalid",
    }
    assert result.stdout == ""


def test_code_usage_errors_name_the_command_to_get_help_for() -> None:
    plain = _invoke(rvs_app, "code", "repo", "view", "--bogus")
    as_json = _invoke(rvs_app, "--json", "code", "repo", "view", "--bogus")

    assert plain.exit_code == 2
    assert "No such option: --bogus" in plain.stderr
    assert "Try 'rvs code repo view -h' for help." in plain.stderr
    assert as_json.exit_code == 2
    assert json.loads(as_json.stderr) == {
        "level": "error",
        "message": "No such option: --bogus. Run `rvs code repo view --help` for usage.",
        "code": "UsageInvalid",
    }
