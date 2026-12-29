"""Top-level native package-manager passthrough commands."""

from typing import TYPE_CHECKING, Annotated

import typer
from typer.core import TyperCommand


if TYPE_CHECKING:
    from . import runner


_ACCOUNT_HELP = "Typed account handle (user:USERNAME or org:HANDLE) or a bare handle."


PASSTHROUGH_CONTEXT = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    # Maven -D properties are parsed as combined short options by Click. Keeping
    # -h as an eager wrapper flag makes a value such as `-Dartifact=org.apache...`
    # print RVS help and exit successfully instead of launching Maven.
    "help_option_names": ["--help"],
}


_HELP = "--help"
# Stands for a tool's own `--help` while Click parses the wrapper's options.
_HIDDEN_HELP = "\0rvs-native-help"


class PassthroughCommand(TyperCommand):
    """A native wrapper command that keeps `--` where the user put it.

    Click consumes the first `--`, so `rvs npm exec -- eslint --fix` would run
    `npm exec eslint --fix` and npm would read `--fix` as its own option. Only
    the arguments before the first `--` are parsed for wrapper options; the
    separator and everything after it reach the native tool unchanged.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        split = args.index("--") if "--" in args else len(args)
        head = self._hide_native_help(args[:split])
        super().parse_args(ctx, head)
        ctx.args = [_HELP if arg == _HIDDEN_HELP else arg for arg in ctx.args]
        if split == len(args):
            return ctx.args
        if not ctx.args:
            # `rvs uv --rvs-target X -- pip install y`: the `--` only ends the
            # wrapper's options, as it did before, and is not the tool's.
            ctx.args = args[split + 1 :]
        else:
            ctx.args = [*ctx.args, *args[split:]]
        return ctx.args

    def _hide_native_help(self, args: list[str]) -> list[str]:
        """Keep a `--help` after the tool's first argument for the tool.

        `rvs uv run pytest --help` shows pytest's help, as `uv run pytest
        --help` does; `rvs uv --help` still shows the wrapper's.
        """
        takes_value = {
            name
            for param in self.params
            if param.param_type_name == "option" and not getattr(param, "is_flag", True)
            for name in param.opts
        }
        index = 0
        while index < len(args):
            arg = args[index]
            if not arg.startswith("-"):
                break
            index += 2 if arg in takes_value else 1
        return [*args[:index], *(_HIDDEN_HELP if arg == _HELP else arg for arg in args[index:])]


def _options(
    profile: str | None,
    target: str | None,
    account: str | None,
    account_ref: str | None,
    native_config: str,
    yes: bool = False,
    *,
    python: str | None = None,
) -> runner.NativeOptions:
    from . import runner

    return runner.NativeOptions(
        yes=yes,
        profile=profile,
        target=target,
        account=account,
        account_ref=account_ref,
        native_config=runner.normalize_policy(native_config),
        python=python,
    )


def _run(tool: runner.NativeTool, ctx: typer.Context, options: runner.NativeOptions) -> None:
    from . import runner

    runner.run(tool, list(ctx.args), options)


_NATIVE_CONFIG_HELP = "Native config policy: respect, override, or isolate."
# These tools read a project pin (`rvs art native init`).
_PINNED_NATIVE_CONFIG_HELP = (
    "Native config policy: respect (default; a project pin comes before your selection), "
    "override (your selection comes before the pin for installs), or isolate (also ignore "
    "user and global tool config; uv ignores every config file)."
)


def _native_config_option() -> str:
    return "respect"


def pip(
    ctx: typer.Context,
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_NATIVE_CONFIG_HELP,
    ),
    rvs_python: str | None = typer.Option(
        None,
        "--rvs-python",
        help="Run `PYTHON -m pip` with this interpreter (a path or a command on PATH) "
        "instead of the first pip on PATH.",
    ),
) -> None:
    from ..runtime import tools

    python = tools.interpreter(rvs_python) if rvs_python is not None else None
    options = _options(
        rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, python=python
    )
    _run("pip", ctx, options)


def uv(
    ctx: typer.Context,
    rvs_yes: bool = typer.Option(False, "--rvs-yes", help="Skip publishing confirmation."),
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_PINNED_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "uv",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


def twine(
    ctx: typer.Context,
    rvs_yes: bool = typer.Option(False, "--rvs-yes", help="Skip publishing confirmation."),
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "twine",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


def python(
    ctx: typer.Context,
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "python",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config),
    )


def npm(
    ctx: typer.Context,
    rvs_yes: bool = typer.Option(False, "--rvs-yes", help="Skip publishing confirmation."),
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_PINNED_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "npm",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


def pnpm(
    ctx: typer.Context,
    rvs_yes: bool = typer.Option(False, "--rvs-yes", help="Skip publishing confirmation."),
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_PINNED_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "pnpm",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


def mvn(
    ctx: typer.Context,
    rvs_yes: bool = typer.Option(False, "--rvs-yes", help="Skip publishing confirmation."),
    rvs_profile: str | None = typer.Option(None, "--rvs-profile", help="Local CLI profile."),
    rvs_target: str | None = typer.Option(
        None, "--rvs-target", help="Repository or mirror for this command."
    ),
    rvs_account: str | None = typer.Option(None, "--rvs-account", help=_ACCOUNT_HELP),
    rvs_account_ref: str | None = typer.Option(
        None,
        "--rvs-account-ref",
        help="Typed account reference for advanced use.",
        hidden=True,
    ),
    rvs_native_config: str = typer.Option(
        _native_config_option(),
        "--rvs-native-config",
        help=_NATIVE_CONFIG_HELP,
    ),
) -> None:
    _run(
        "mvn",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


# The wrapper options of the commands below.
_Yes = Annotated[bool, typer.Option("--rvs-yes", help="Skip publishing confirmation.")]
_Profile = Annotated[str | None, typer.Option("--rvs-profile", help="Local CLI profile.")]
_Target = Annotated[
    str | None, typer.Option("--rvs-target", help="Repository or mirror for this command.")
]
_Account = Annotated[str | None, typer.Option("--rvs-account", help=_ACCOUNT_HELP)]
_AccountRef = Annotated[
    str | None,
    typer.Option(
        "--rvs-account-ref", help="Typed account reference for advanced use.", hidden=True
    ),
]
_NativeConfig = Annotated[str, typer.Option("--rvs-native-config", help=_NATIVE_CONFIG_HELP)]
_PinnedNativeConfig = Annotated[
    str, typer.Option("--rvs-native-config", help=_PINNED_NATIVE_CONFIG_HELP)
]


def cargo(
    ctx: typer.Context,
    rvs_yes: _Yes = False,
    rvs_profile: _Profile = None,
    rvs_target: _Target = None,
    rvs_account: _Account = None,
    rvs_account_ref: _AccountRef = None,
    rvs_native_config: _PinnedNativeConfig = _native_config_option(),
) -> None:
    _run(
        "cargo",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


def dotnet(
    ctx: typer.Context,
    rvs_yes: _Yes = False,
    rvs_profile: _Profile = None,
    rvs_target: _Target = None,
    rvs_account: _Account = None,
    rvs_account_ref: _AccountRef = None,
    rvs_native_config: _PinnedNativeConfig = _native_config_option(),
) -> None:
    _run(
        "dotnet",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )


# `go` and `composer` publish nothing, so they have no question to skip.
def go(
    ctx: typer.Context,
    rvs_profile: _Profile = None,
    rvs_target: _Target = None,
    rvs_account: _Account = None,
    rvs_account_ref: _AccountRef = None,
    rvs_native_config: _NativeConfig = _native_config_option(),
) -> None:
    _run(
        "go",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config),
    )


def composer(
    ctx: typer.Context,
    rvs_profile: _Profile = None,
    rvs_target: _Target = None,
    rvs_account: _Account = None,
    rvs_account_ref: _AccountRef = None,
    rvs_native_config: _PinnedNativeConfig = _native_config_option(),
) -> None:
    _run(
        "composer",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config),
    )
