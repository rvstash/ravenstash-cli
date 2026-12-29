import annotationlib
import inspect
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
import typer
from click import Context, unstyle
from rvs import config as cfg_mod
from rvs.cli import LAZY_COMMANDS, LazyCommand, app
from rvs.secrets import SECRETS_COMMANDS_HIDDEN
from typer.core import TyperGroup
from typer.main import get_command
from typer.testing import CliRunner


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


runner = CliRunner()
STAGING_API_URL = "https://control.example.test"


def _isolate_config(monkeypatch, tmp_path: Path, content: str = "") -> None:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    normalized = content or 'default_profile = "default"\n'
    if "schema_version" not in normalized:
        normalized = f"schema_version = 1\n{normalized}"
    config_file.write_text(normalized, encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)


def test_root_help_exposes_clean_public_command_surface() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    for command in (
        "pip",
        "uv",
        "twine",
        "python",
        "npm",
        "pnpm",
        "mvn",
        "auth",
        "profile",
        "account",
        "status",
        "runtime",
        "art",
        "code",
        "secrets",
    ):
        assert command in result.output


def test_root_help_groups_commands_by_ecosystem() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    help_output = unstyle(result.output)
    expected_panels = (
        ("Python tools", ("pip", "python", "twine", "uv")),
        ("Node.js tools", ("npm", "pnpm")),
        ("JVM tools", ("mvn",)),
        ("Rust tools", ("cargo",)),
        (".NET tools", ("dotnet",)),
        ("Go tools", ("go",)),
        ("PHP tools", ("composer",)),
        ("Container tools", ("docker", "oras")),
        ("Helm tools", ("helm",)),
        ("Artifact management", ("art",)),
        ("Git hosting", ("code",)),
        ("Secrets management", ("secrets",)),
        (
            "Account and configuration",
            ("account", "auth", "gpg-key", "profile", "ssh-key", "status"),
        ),
        ("Setup and maintenance", ("runtime", "update")),
    )

    for title, _ in expected_panels:
        assert title in help_output

    root_command = get_command(app)
    assert isinstance(root_command, TyperGroup)
    context = Context(root_command)
    ordered_commands = []
    for title, commands in expected_panels:
        for command_name in commands:
            command = root_command.get_command(context, command_name)
            assert command is not None
            assert getattr(command, "rich_help_panel", None) == title
            ordered_commands.append(command_name)

    visible_commands = [
        command_name
        for command_name in root_command.list_commands(context)
        if not getattr(root_command.get_command(context, command_name), "hidden", False)
    ]
    assert visible_commands == ordered_commands


def test_secrets_is_visible_in_the_secrets_management_panel() -> None:
    root_command = get_command(app)
    assert isinstance(root_command, TyperGroup)
    command = root_command.get_command(Context(root_command), "secrets")

    assert SECRETS_COMMANDS_HIDDEN is False
    assert command is not None
    assert getattr(command, "hidden", True) is False
    assert getattr(command, "rich_help_panel", None) == "Secrets management"
    help_output = unstyle(runner.invoke(app, ["--help"]).output)
    # The panel sits between Git hosting and the account panel.
    assert (
        help_output.index("Git hosting")
        < help_output.index("Secrets management")
        < help_output.index("Account and configuration")
    )
    group_help = runner.invoke(app, ["secrets", "--help"])
    assert group_help.exit_code == 0
    assert "init" in unstyle(group_help.output)


# Every command of the secrets group, by subgroup.
SECRETS_COMMANDS = {
    (): (
        "status",
        "init",
        "list",
        "get",
        "export",
        "example-env",
        "run",
        "set",
        "delete",
        "rollback",
        "history",
        "import",
        "change",
        "project",
        "environment",
        "folder",
        "include",
    ),
    ("change",): ("list", "show", "revert"),
    ("include",): ("list", "add", "remove", "move"),
    ("project",): ("list", "show", "create"),
    ("environment",): ("list", "create"),
    ("folder",): ("list", "create", "rename", "delete"),
}


@pytest.mark.parametrize("group", list(SECRETS_COMMANDS), ids=lambda group: " ".join(group) or "-")
def test_secrets_group_lists_every_command(group: tuple[str, ...]) -> None:
    result = runner.invoke(app, ["secrets", *group, "--help"])
    shown = unstyle(result.output)

    assert result.exit_code == 0
    for name in SECRETS_COMMANDS[group]:
        assert f" {name} " in shown, name
        assert runner.invoke(app, ["secrets", *group, name, "--help"]).exit_code == 0


@pytest.mark.parametrize("name", ["secret", "sec", "env", "vault"])
def test_secrets_group_has_no_aliases(name: str) -> None:
    root_command = get_command(app)
    assert isinstance(root_command, TyperGroup)

    assert root_command.get_command(Context(root_command), name) is None
    for arguments in ([name], [name, "--help"]):
        assert runner.invoke(app, arguments).exit_code == 2


def test_typo_suggestions_never_name_a_hidden_group() -> None:
    result = runner.invoke(app, ["integratio"])

    assert result.exit_code == 2
    assert "Did you mean" not in unstyle(result.output)


@pytest.mark.parametrize(("typed", "suggested"), [("statu", "status"), ("secrts", "secrets")])
def test_typo_suggestions_name_visible_commands(typed: str, suggested: str) -> None:
    result = runner.invoke(app, [typed])

    assert result.exit_code == 2
    assert f"Did you mean '{suggested}'?" in unstyle(result.output)


def test_context_commands_are_separated_from_auth_help() -> None:
    auth_result = runner.invoke(app, ["auth", "--help"])
    profile_result = runner.invoke(app, ["profile", "--help"])
    account_result = runner.invoke(app, ["account", "--help"])

    assert auth_result.exit_code == 0
    assert "Manage named local CLI profiles" not in auth_result.output
    assert "login" in auth_result.output
    assert profile_result.exit_code == 0
    assert "current" in profile_result.output
    assert "use" in profile_result.output
    assert "switch" not in profile_result.output
    assert account_result.exit_code == 0
    assert "switch" in account_result.output
    assert not any(line.strip().startswith("│ use ") for line in account_result.output.splitlines())


def test_root_without_args_shows_help() -> None:
    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert "Ravenstash developer CLI" in result.output


def test_version_option_prints_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.startswith("Ravenstash CLI ")


@pytest.mark.parametrize("alias", ["art"])
def test_repo_commands_are_registered(alias: str) -> None:
    repo_result = runner.invoke(app, [alias, "repo", "--help"])

    assert repo_result.exit_code == 0
    for command in ("list", "create", "show"):
        assert command in repo_result.output


def test_artifact_commands_are_one_command_group() -> None:
    names = [lazy.name for lazy in LAZY_COMMANDS]
    assert names.count("art") == 1
    assert len(names) == len(set(names))


def test_artifact_help_prints_no_deprecation_warning() -> None:
    result = runner.invoke(app, ["art", "--help"])
    assert result.exit_code == 0
    assert "DeprecationWarning" not in result.stderr


def test_repo_list_filters_by_format() -> None:
    result = runner.invoke(app, ["art", "repo", "list", "--help"])

    assert result.exit_code == 0
    assert "--format" in unstyle(result.output)


@pytest.mark.parametrize("command", ["docker", "helm", "oras"])
def test_container_wrappers_reject_unknown_rvs_options(command: str) -> None:
    result = runner.invoke(app, [command, "--rvs-unknown", "acme/packages", "version"])

    assert result.exit_code == 1
    assert "Unknown rvs option. Use --rvs-target for the target." in result.output


def _command_paths(command: object, prefix: str = "") -> Iterator[str]:
    yield prefix
    if isinstance(command, TyperGroup):
        context = Context(command)
        for name in command.list_commands(context):
            subcommand = command.get_command(context, name)
            assert subcommand is not None
            yield from _command_paths(subcommand, f"{prefix} {name}".strip())


def test_every_command_signature_resolves_at_runtime() -> None:
    # Annotations are evaluated lazily, and Typer evaluates each command's
    # signature when it builds the command tree. A name imported only for type
    # checking in a command signature would fail here instead of in the field.
    for lazy in LAZY_COMMANDS:
        target = lazy.target()
        callbacks = (
            [command.callback for command in target.registered_commands]
            if isinstance(target, typer.Typer)
            else [target]
        )
        for callback in callbacks:
            assert callback is not None
            annotationlib.get_annotations(callback, format=annotationlib.Format.VALUE)

    paths = set(_command_paths(get_command(app)))

    assert {"auth login", "art token mint", "status"} <= paths
    assert {"art package tag list", "art package tag set", "art package tag delete"} <= paths


def test_package_tag_commands_are_listed_in_workflow_order() -> None:
    package_result = runner.invoke(app, ["art", "package", "--help"])
    tag_result = runner.invoke(app, ["art", "package", "tag", "--help"])

    assert package_result.exit_code == 0
    assert tag_result.exit_code == 0
    assert "tag" in unstyle(package_result.output)
    group: object = get_command(app)
    for name in ("art", "package", "tag"):
        assert isinstance(group, TyperGroup)
        group = group.get_command(Context(group), name)
    assert isinstance(group, TyperGroup)
    assert group.list_commands(Context(group)) == ["list", "set", "delete"]
    assert "Package tags move, unlike OCI tags" in unstyle(
        runner.invoke(app, ["art", "package", "tag", "set", "--help"]).output
    )


# ── Lazy command groups ──────────────────────────────────────────────────────

# The modules of the lazy commands; a command line imports only its own.
LAZY_MODULES = {
    "rvs.account.commands",
    "rvs.artifacts.commands",
    "rvs.auth.commands",
    "rvs.ci.commands",
    "rvs.code.commands",
    "rvs.code.gpg_keys",
    "rvs.code.ssh_keys",
    "rvs.integrations.commands",
    "rvs.net.commands",
    "rvs.runtime.commands",
    "rvs.status",
    "rvs.update",
}


@pytest.mark.parametrize("lazy", LAZY_COMMANDS, ids=lambda lazy: lazy.name)
def test_lazy_commands_are_listed_as_their_modules_describe_them(lazy: LazyCommand) -> None:
    command = lazy.load()
    help_text = inspect.cleandoc(command.help or "").split("\n\n")[0].replace("\n", " ")

    assert command.name == lazy.name
    assert help_text == lazy.help
    assert command.hidden == lazy.hidden
    assert getattr(command, "rich_help_panel", None) == lazy.panel


def test_an_unknown_lazy_command_has_no_module() -> None:
    with pytest.raises(KeyError):
        LazyCommand("nope", "Nothing.", None).target()


def test_help_completion_and_typos_load_no_lazy_command(monkeypatch) -> None:
    loaded: list[str] = []
    real_target = LazyCommand.target
    monkeypatch.setattr(
        LazyCommand, "target", lambda self: loaded.append(self.name) or real_target(self)
    )

    def complete(words: str) -> list[str]:
        result = runner.invoke(
            app,
            [],
            env={"_RVS_COMPLETE": "complete_bash", "COMP_WORDS": words, "COMP_CWORD": "1"},
        )
        assert result.exit_code == 0, result.output
        return result.stdout.split()

    help_output = unstyle(runner.invoke(app, ["--help"]).stdout)
    assert loaded == []
    for lazy in LAZY_COMMANDS:
        assert (f" {lazy.name} " in help_output) is not lazy.hidden
        if not lazy.hidden:
            assert " ".join(lazy.help.split()[:3]) in help_output

    assert complete("rvs a") == ["art", "account", "auth"]
    assert complete("rvs cod") == ["code"]
    typo = runner.invoke(app, ["cod"])
    assert typo.exit_code == 2
    assert "Did you mean 'code'?" in typo.stderr
    assert loaded == []

    result = runner.invoke(
        app,
        [],
        env={"_RVS_COMPLETE": "complete_bash", "COMP_WORDS": "rvs code re", "COMP_CWORD": "2"},
    )
    assert result.stdout.split() == ["repo", "release"]
    assert loaded == ["code"]


@pytest.mark.parametrize(
    ("args", "modules"),
    [
        (["--help"], set()),
        (["code", "repo", "view", "--help"], {"rvs.code.commands"}),
        (["ci", "run", "list", "--help"], {"rvs.ci.commands"}),
        (["update", "--help"], {"rvs.update"}),
        (["net", "list", "--help"], {"rvs.net.commands"}),
        (["network", "list", "--help"], {"rvs.net.commands"}),
        (["runtime", "--help"], {"rvs.runtime.commands"}),
        # `rvs auth` uses the account commands.
        (["auth", "--help"], {"rvs.auth.commands", "rvs.account.commands"}),
    ],
)
def test_a_command_line_imports_only_its_own_group(args: list[str], modules: set[str]) -> None:
    script = (
        "import sys\n"
        "from rvs.cli import app\n"
        "try:\n"
        "    app(sys.argv[1:], prog_name='rvs')\n"
        "except SystemExit:\n"
        "    pass\n"
        "print(' '.join(sys.modules), file=sys.stderr)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        check=True,
        env=dict(os.environ),
    )

    assert LAZY_MODULES & set(result.stderr.split()) == modules
