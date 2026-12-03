"""Top-level native package-manager passthrough commands."""

from typing import TYPE_CHECKING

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


class PassthroughCommand(TyperCommand):
    """A native wrapper command that keeps `--` where the user put it.

    Click consumes the first `--`, so `rvs npm exec -- eslint --fix` would run
    `npm exec eslint --fix` and npm would read `--fix` as its own option. Only
    the arguments before the first `--` are parsed for wrapper options; the
    separator and everything after it reach the native tool unchanged.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        if "--" not in args:
            return super().parse_args(ctx, args)
        split = args.index("--")
        super().parse_args(ctx, args[:split])
        if not ctx.args:
            # `rvs uv --rvs-target X -- pip install y`: the `--` only ends the
            # wrapper's options, as it did before, and is not the tool's.
            ctx.args = args[split + 1 :]
        else:
            ctx.args = [*ctx.args, *args[split:]]
        return ctx.args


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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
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
        help="Native config policy: respect, override, or isolate.",
    ),
) -> None:
    _run(
        "mvn",
        ctx,
        _options(rvs_profile, rvs_target, rvs_account, rvs_account_ref, rvs_native_config, rvs_yes),
    )
