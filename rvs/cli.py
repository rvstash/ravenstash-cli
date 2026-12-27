"""Root command wiring for the Ravenstash developer CLI.

The command groups, and the single commands that import much, load lazily: they
are listed in :data:`LAZY_COMMANDS`, so `rvs --help` and shell completion show
them without importing them, and a command line imports only the module of the
command it runs.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path  # noqa: TC003 - Typer resolves command annotations at runtime.
from typing import TYPE_CHECKING, Any

import typer
from typer.core import TyperCommand, TyperGroup

from .ci import CI_COMMANDS_HIDDEN
from .code import CODE_COMMANDS_HIDDEN
from .identity import COMMAND, PACKAGE_NAME, PRODUCT_NAME
from .installations import Installation, write_receipt
from .native import NEW_FORMAT_COMMANDS_HIDDEN
from .native import commands as native_commands
from .net import NET_COMMANDS_HIDDEN
from .oci import commands as oci_commands
from .secrets import SECRETS_COMMANDS_HIDDEN


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from typer._click import Command as ClickCommand


PYTHON_TOOLS_PANEL = "Python tools"
NODE_TOOLS_PANEL = "Node.js tools"
JVM_TOOLS_PANEL = "JVM tools"
RUST_TOOLS_PANEL = "Rust tools"
DOTNET_TOOLS_PANEL = ".NET tools"
GO_TOOLS_PANEL = "Go tools"
PHP_TOOLS_PANEL = "PHP tools"
CONTAINER_TOOLS_PANEL = "Container tools"
HELM_TOOLS_PANEL = "Helm tools"
ARTIFACT_MANAGEMENT_PANEL = "Artifact management"
GIT_HOSTING_PANEL = "Git hosting"
NETWORKING_PANEL = "Networking"
SECRETS_MANAGEMENT_PANEL = "Secrets management"
ACCOUNT_CONFIGURATION_PANEL = "Account and configuration"
SETUP_MAINTENANCE_PANEL = "Setup and maintenance"

# Root help panels in display order. A panel shows only when a visible command
# uses it; a new product panel goes after the Git hosting panel, before the
# account panel.
_HELP_PANELS = (
    PYTHON_TOOLS_PANEL,
    NODE_TOOLS_PANEL,
    JVM_TOOLS_PANEL,
    RUST_TOOLS_PANEL,
    DOTNET_TOOLS_PANEL,
    GO_TOOLS_PANEL,
    PHP_TOOLS_PANEL,
    CONTAINER_TOOLS_PANEL,
    HELM_TOOLS_PANEL,
    ARTIFACT_MANAGEMENT_PANEL,
    GIT_HOSTING_PANEL,
    NETWORKING_PANEL,
    SECRETS_MANAGEMENT_PANEL,
    ACCOUNT_CONFIGURATION_PANEL,
    SETUP_MAINTENANCE_PANEL,
)
_HELP_PANEL_ORDER = {panel: position for position, panel in enumerate(_HELP_PANELS)}

_NET_HELP = (
    "Join this device to Ravenstash private networks, and manage networks, devices, "
    "registration keys, and access policies."
)


@dataclass(frozen=True)
class LazyCommand:
    """A root command group or command whose module loads only when it runs.

    ``help`` is the first paragraph of the command's own help, which
    `rvs --help` shows; tests/test_cli_structure.py checks that they agree.
    """

    name: str
    help: str
    panel: str | None
    hidden: bool = False

    def target(self) -> typer.Typer | Callable[..., Any]:
        """Import the command's module; return its Typer app or command function."""
        return _import(self.name)

    def load(self) -> ClickCommand:
        """Import the command and build it as ``app.add_typer`` or ``app.command`` would."""
        target = self.target()
        holder = typer.Typer()
        if isinstance(target, typer.Typer):
            holder.add_typer(target, name=self.name, rich_help_panel=self.panel, hidden=self.hidden)
        else:
            holder.command(self.name, rich_help_panel=self.panel, hidden=self.hidden)(target)
        return typer.main.get_group(holder).commands[self.name]


LAZY_COMMANDS = (
    LazyCommand(
        "auth",
        "Authenticate a Ravenstash user and manage local credentials.",
        ACCOUNT_CONFIGURATION_PANEL,
    ),
    LazyCommand("profile", "Manage named local CLI profiles.", ACCOUNT_CONFIGURATION_PANEL),
    LazyCommand(
        "account",
        "Choose the personal account or organization to use.",
        ACCOUNT_CONFIGURATION_PANEL,
    ),
    LazyCommand(
        "status",
        "Show who is signed in and what the CLI currently acts on.",
        ACCOUNT_CONFIGURATION_PANEL,
    ),
    LazyCommand(
        "ssh-key",
        "Manage the SSH keys you use for Git over SSH and for signing commits and tags.",
        ACCOUNT_CONFIGURATION_PANEL,
        hidden=CODE_COMMANDS_HIDDEN,
    ),
    LazyCommand(
        "gpg-key",
        "Manage the GPG keys you sign commits and tags with.",
        ACCOUNT_CONFIGURATION_PANEL,
        hidden=CODE_COMMANDS_HIDDEN,
    ),
    LazyCommand(
        "runtime",
        "Install and manage local Python, Node.js, and Java runtimes.",
        SETUP_MAINTENANCE_PANEL,
    ),
    LazyCommand(
        "art",
        "Manage repositories for packages, container images, and Helm charts.",
        ARTIFACT_MANAGEMENT_PANEL,
    ),
    LazyCommand(
        "code",
        "Work with Ravenstash Git repositories: repositories, pull requests, issues, and "
        "more. Clone, fetch, and push with plain git.",
        GIT_HOSTING_PANEL,
        hidden=CODE_COMMANDS_HIDDEN,
    ),
    LazyCommand(
        "ci",
        "Run workflows for Git repositories: turn CI on, follow runs, and manage secrets and "
        "variables.",
        GIT_HOSTING_PANEL,
        hidden=CI_COMMANDS_HIDDEN,
    ),
    LazyCommand("net", _NET_HELP, NETWORKING_PANEL, hidden=NET_COMMANDS_HIDDEN),
    # `rvs network` is the same group as `rvs net`, never listed in `rvs --help`.
    LazyCommand("network", _NET_HELP, NETWORKING_PANEL, hidden=True),
    LazyCommand(
        "secrets",
        "Manage secrets: projects, environments, folders, and values.",
        SECRETS_MANAGEMENT_PANEL,
        hidden=SECRETS_COMMANDS_HIDDEN,
    ),
    LazyCommand(
        "update",
        "Check for a Ravenstash CLI update, or install it with --apply.",
        SETUP_MAINTENANCE_PANEL,
    ),
    # Adapters for third-party tools; they call rvs, people rarely do.
    LazyCommand(
        "integration",
        "Adapters that let third-party tools route work through rvs.",
        None,
        hidden=True,
    ),
)


def _import(name: str) -> typer.Typer | Callable[..., Any]:
    """The Typer app or command function of the lazy command *name*.

    The imports are written out, rather than built from module names, so that
    PyInstaller still finds the modules.
    """
    match name:
        case "auth":
            from .auth.commands import app as auth_app

            return auth_app
        case "profile":
            from .auth.commands import profile_app

            return profile_app
        case "account":
            from .account.commands import app as account_app

            return account_app
        case "status":
            from .status import status

            return status
        case "ssh-key":
            from .code.ssh_keys import app as ssh_key_app

            return ssh_key_app
        case "gpg-key":
            from .code.gpg_keys import app as gpg_key_app

            return gpg_key_app
        case "runtime":
            from .runtime.commands import app as runtime_app

            return runtime_app
        case "art":
            from .artifacts.commands import app as artifacts_app

            return artifacts_app
        case "code":
            from .code.commands import app as code_app

            return code_app
        case "ci":
            from .ci.commands import app as ci_app

            return ci_app
        case "net" | "network":
            from .net.commands import app as net_app

            return net_app
        case "secrets":
            from .secrets.commands import app as secrets_app

            return secrets_app
        case "update":
            from .update import update

            return update
        case "integration":
            from .integrations.commands import app as integration_app

            return integration_app
    raise KeyError(name)


class _Unloaded(TyperCommand):
    """Stands for a :class:`LazyCommand` in help and completion until it is used."""

    def __init__(self, lazy: LazyCommand) -> None:
        super().__init__(lazy.name, help=lazy.help, hidden=lazy.hidden, rich_help_panel=lazy.panel)
        self.lazy = lazy


class CategorizedHelpGroup(TyperGroup):
    """Order root help panels and commands, and load each lazy command when it is used.

    Help and shell completion list the lazy commands without loading them;
    resolving a command line, or any other :meth:`get_command`, loads the one
    it names.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._listing = False
        for lazy in LAZY_COMMANDS:
            self.commands[lazy.name] = _Unloaded(lazy)

    @contextmanager
    def _list_only(self) -> Iterator[None]:
        self._listing = True
        try:
            yield
        finally:
            self._listing = False

    def get_command(self, ctx: typer.Context, cmd_name: str) -> ClickCommand | None:
        command = self.commands.get(cmd_name)
        if isinstance(command, _Unloaded) and not self._listing:
            command = self.commands[cmd_name] = command.lazy.load()
        return command

    def format_help(self, ctx: typer.Context, formatter: Any) -> None:
        with self._list_only():
            super().format_help(ctx, formatter)

    def shell_complete(self, ctx: typer.Context, incomplete: str) -> list[Any]:
        with self._list_only():
            return super().shell_complete(ctx, incomplete)

    def list_commands(self, ctx: typer.Context) -> list[str]:
        command_names = super().list_commands(ctx)

        def help_order(command_name: str) -> tuple[int, str]:
            panel = getattr(self.commands.get(command_name), "rich_help_panel", None)
            panel_order = (
                _HELP_PANEL_ORDER.get(panel, len(_HELP_PANEL_ORDER))
                if isinstance(panel, str)
                else len(_HELP_PANEL_ORDER)
            )
            return (panel_order, command_name.casefold())

        return sorted(command_names, key=help_order)

    def resolve_command(
        self, ctx: typer.Context, args: list[str]
    ) -> tuple[str | None, Any, list[str]]:
        """Suggest only visible commands for a typo, so a hidden group stays unmentioned.

        Typer's own suggestions list every registered command, hidden ones too.
        """
        suggest = self.suggest_commands
        self.suggest_commands = False
        try:
            return super().resolve_command(ctx, args)
        except typer.TyperException as exc:  # Typer's bundled Click raises its UsageError
            message = getattr(exc, "message", None)
            if suggest and args and isinstance(message, str):
                visible = [name for name, command in self.commands.items() if not command.hidden]
                if matches := get_close_matches(args[0], visible):
                    suggestions = ", ".join(f"{match!r}" for match in matches)
                    exc.message = f"{message.rstrip('.')}. Did you mean {suggestions}?"  # type: ignore[attr-defined]
            raise
        finally:
            self.suggest_commands = suggest


app = typer.Typer(
    name=COMMAND,
    cls=CategorizedHelpGroup,
    help="Ravenstash developer CLI.",
    no_args_is_help=False,
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


@app.command("_record-install", hidden=True)
def _record_install(
    output_path: Path = typer.Option(..., "--output"),
    scope: str = typer.Option(..., "--scope"),
    version: str = typer.Option(..., "--version"),
    channel: str = typer.Option(..., "--channel"),
    target: str = typer.Option(..., "--target"),
    install_root: Path = typer.Option(..., "--install-root"),
    bin_directory: Path = typer.Option(..., "--bin-directory"),
) -> None:
    """Write the validated, non-secret receipt used by the portable updater."""

    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as package_version

    from .installations import platform_target

    try:
        running_version = package_version(PACKAGE_NAME)
    except PackageNotFoundError:
        running_version = "dev"
    if version != running_version:
        raise typer.BadParameter("receipt version does not match the running rvs executable")
    if target != platform_target():
        raise typer.BadParameter("receipt target does not match the running rvs executable")
    write_receipt(
        output_path,
        Installation(
            schema=1,
            method="portable",
            scope=scope,
            version=version,
            channel=channel,
            target=target,
            install_root=str(install_root.resolve()),
            bin_directory=str(bin_directory.resolve()),
        ),
    )


app.command(
    "pip",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run pip with temporary access to a Ravenstash PyPI repository.",
    rich_help_panel=PYTHON_TOOLS_PANEL,
)(native_commands.pip)
app.command(
    "uv",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run uv with temporary access to a Ravenstash PyPI repository.",
    rich_help_panel=PYTHON_TOOLS_PANEL,
)(native_commands.uv)
app.command(
    "twine",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run Twine with temporary access to publish to Ravenstash.",
    rich_help_panel=PYTHON_TOOLS_PANEL,
)(native_commands.twine)
app.command(
    "python",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run `python -m build` with temporary access to a Ravenstash PyPI repository.",
    rich_help_panel=PYTHON_TOOLS_PANEL,
)(native_commands.python)
app.command(
    "npm",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run npm with temporary access to a Ravenstash npm repository.",
    rich_help_panel=NODE_TOOLS_PANEL,
)(native_commands.npm)
app.command(
    "pnpm",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run pnpm with temporary access to a Ravenstash npm repository.",
    rich_help_panel=NODE_TOOLS_PANEL,
)(native_commands.pnpm)
app.command(
    "mvn",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run Maven with temporary access to a Ravenstash Maven repository.",
    rich_help_panel=JVM_TOOLS_PANEL,
)(native_commands.mvn)
app.command(
    "cargo",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run Cargo with temporary access to a Ravenstash Cargo repository.",
    rich_help_panel=RUST_TOOLS_PANEL,
    hidden=NEW_FORMAT_COMMANDS_HIDDEN,
)(native_commands.cargo)
app.command(
    "dotnet",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run dotnet with temporary access to a Ravenstash NuGet repository.",
    rich_help_panel=DOTNET_TOOLS_PANEL,
    hidden=NEW_FORMAT_COMMANDS_HIDDEN,
)(native_commands.dotnet)
app.command(
    "go",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run go with temporary access to a Ravenstash Go repository.",
    rich_help_panel=GO_TOOLS_PANEL,
    hidden=NEW_FORMAT_COMMANDS_HIDDEN,
)(native_commands.go)
app.command(
    "composer",
    cls=native_commands.PassthroughCommand,
    context_settings=native_commands.PASSTHROUGH_CONTEXT,
    help="Run Composer with temporary access to a Ravenstash Composer repository.",
    rich_help_panel=PHP_TOOLS_PANEL,
    hidden=NEW_FORMAT_COMMANDS_HIDDEN,
)(native_commands.composer)
app.command(
    "docker",
    context_settings=oci_commands.PASSTHROUGH_CONTEXT,
    help="Run Docker with temporary access; push, pull, and tag accept private image paths.",
    rich_help_panel=CONTAINER_TOOLS_PANEL,
)(oci_commands.docker)
app.command(
    "helm",
    context_settings=oci_commands.PASSTHROUGH_CONTEXT,
    help="Run Helm with temporary access and selected-repository chart paths.",
    rich_help_panel=HELM_TOOLS_PANEL,
)(oci_commands.helm)
app.command(
    "oras",
    context_settings=oci_commands.PASSTHROUGH_CONTEXT,
    help="Run ORAS with temporary access to an OCI-enabled repository.",
    rich_help_panel=CONTAINER_TOOLS_PANEL,
)(oci_commands.oras)


def _version_callback(value: bool) -> None:
    if value:
        from importlib.metadata import PackageNotFoundError, version

        try:
            v = version(PACKAGE_NAME)
        except PackageNotFoundError:
            v = "dev"
        typer.echo(f"{PRODUCT_NAME} {v}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Print version and exit.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Print output from rvs as JSON.",
    ),
) -> None:
    """Ravenstash developer CLI."""
    from . import output

    output.set_json(json_output)
    if ctx.invoked_subcommand is None and not version:
        typer.echo(ctx.get_help())
        raise typer.Exit()
