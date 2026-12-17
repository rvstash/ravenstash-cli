"""Typer classes and options shared by every `rvs code` command group.

Create each group with :class:`CodeTyper`; its commands then accept a bare
``--json`` (which lists the fields), and click's usage errors use the error
envelope under root ``--json``. A command that passes arguments to git after
``--`` uses ``cls=PassthroughCommand`` and reads them with :func:`passthrough`.
"""

import sys
from typing import TYPE_CHECKING, Any

import typer

# Typer vendors its own click; its usage errors are not ``click.UsageError``.
from typer._click.exceptions import UsageError as ClickUsageError
from typer.core import TyperCommand, TyperGroup

from .. import output
from .errors import UsageError, report


if TYPE_CHECKING:
    from collections.abc import Callable


# The value a bare ``--json`` gets; ``fields.selection`` turns it into the field list.
BARE_JSON = ""
_PASSTHROUGH_KEY = "rvs_code_passthrough"


# Options that, as in gh, may be given without a value: the option name maps to
# the value it gets when bare, and to which following word (if any) is its value.
_IMPLICIT_VALUES: dict[str, tuple[str, Callable[[str], bool]]] = {}


def _not_an_option(word: str) -> bool:
    return not word.startswith("-") or word == "-"


def _never(word: str) -> bool:
    return False


def implicit_value(name: str, bare: str, *, takes_next: Callable[[str], bool] = _never) -> str:
    """Register the long option *name* as one whose value may be left out; return *name*.

    It applies to every name of that option (its short form too). Given bare, it gets *bare*. A following word is its value only when
    *takes_next* accepts it; otherwise the value must be attached (``--name=value``).
    """
    _IMPLICIT_VALUES[name] = (bare, takes_next)
    return name


implicit_value("--json", BARE_JSON, takes_next=_not_an_option)


def implicit_value_arguments(
    args: list[str], names: dict[str, tuple[str, Callable[[str], bool]]]
) -> list[str]:
    """Attach the implicit value to each bare option of *names*; stop at ``--``."""
    rewritten: list[str] = []
    for index, arg in enumerate(args):
        if arg == "--":
            rewritten.extend(args[index:])
            break
        spec = names.get(arg)
        if spec is not None:
            bare, takes_next = spec
            following = args[index + 1] if index + 1 < len(args) else None
            if following is None or not takes_next(following):
                rewritten.append(f"{arg}={bare}")
                continue
        rewritten.append(arg)
    return rewritten


def _implicit_values(command: TyperCommand) -> dict[str, tuple[str, Callable[[str], bool]]]:
    """The implicit values of *command*'s options, under every name of each option."""
    found: dict[str, tuple[str, Callable[[str], bool]]] = {}
    for param in command.params:
        names = list(getattr(param, "opts", ()))
        spec = next((_IMPLICIT_VALUES[name] for name in names if name in _IMPLICIT_VALUES), None)
        if spec is not None:
            found.update(dict.fromkeys(names, spec))
    return found


_TRUE = {"1", "t", "true", "yes", "on"}
_FALSE = {"0", "f", "false", "no", "off"}


def flag_option(name: str, help: str) -> Any:
    """A gh boolean flag: ``--name`` turns it on, ``--name=false`` off; read with :func:`flag`."""
    return typer.Option(
        None, implicit_value(name, "true"), metavar="", show_default=False, help=help
    )


def flag(value: str | None, name: str) -> bool | None:
    """Return a :func:`flag_option`'s value: ``None`` when not given."""
    if value is None:
        return None
    word = value.strip().casefold()
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    raise UsageError(f'Invalid value "{value}" for {name}: use true or false.')


def _report_usage(ctx: typer.Context, exc: ClickUsageError) -> None:
    """Under root ``--json``, print click's usage errors as the error envelope (exit 2)."""
    if not output.is_json():
        return
    report(
        UsageError(
            exc.format_message(),
            hint=f"Run `{ctx.command_path} --help` for usage.",
        )
    )


class CodeCommand(TyperCommand):
    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        names = _implicit_values(self)
        if names:
            args = implicit_value_arguments(args, names)
        try:
            return super().parse_args(ctx, args)
        except ClickUsageError as exc:
            _report_usage(ctx, exc)
            raise


class PassthroughCommand(CodeCommand):
    """A command whose arguments after the first ``--`` go to git unchanged."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        if "--" in args:
            index = args.index("--")
            ctx.meta[_PASSTHROUGH_KEY] = args[index + 1 :]
            args = args[:index]
        return super().parse_args(ctx, args)


class CodeGroup(TyperGroup):
    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except ClickUsageError as exc:
            _report_usage(ctx, exc)
            raise

    def resolve_command(self, ctx: typer.Context, args: list[str]) -> Any:
        try:
            return super().resolve_command(ctx, args)
        except ClickUsageError as exc:
            _report_usage(ctx, exc)
            raise


def passthrough(ctx: typer.Context) -> list[str]:
    """Return the arguments given after ``--`` to a :class:`PassthroughCommand`."""
    return list(ctx.meta.get(_PASSTHROUGH_KEY, []))


class CodeTyper(typer.Typer):
    """A Typer app whose commands are :class:`CodeCommand` unless ``cls`` says otherwise."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("cls", CodeGroup)
        kwargs.setdefault("no_args_is_help", True)
        super().__init__(*args, **kwargs)

    def command(self, name: str | None = None, *, cls: Any = None, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().command(name, cls=cls or CodeCommand, **kwargs)


# ── Shared options ───────────────────────────────────────────────────────────

REPO_METAVAR = "NAMESPACE/REPO"
REPO_HELP = (
    "Git repository: NAMESPACE/REPO, a stable in/cr_... or gn/cr_... reference, or a "
    "clone URL. Default: the Git repository of the current checkout's remote."
)
ACCOUNT_HELP = (
    "Account whose namespaces NAMESPACE/REPO is looked up in: user:HANDLE, org:HANDLE, "
    "or a bare handle. Default: the account chosen with `rvs account switch`, else "
    "every account you belong to."
)


def repo_option() -> Any:
    return typer.Option(None, "--repo", "-R", metavar=REPO_METAVAR, help=REPO_HELP)


def account_option() -> Any:
    return typer.Option(None, "--account", help=ACCOUNT_HELP)


def profile_option() -> Any:
    # No short form: gh uses -p for other options (such as `pr create --project`).
    return typer.Option(None, "--profile", help="rvs profile to use.")


def yes_option(help: str = "Skip the confirmation prompt.") -> Any:
    return typer.Option(False, "--yes", "-y", help=help)


def https_option() -> Any:
    return typer.Option(False, "--https", help="Use the HTTPS clone URL for this command.")


def ssh_option() -> Any:
    return typer.Option(False, "--ssh", help="Use the SSH clone URL for this command.")


# ── Terminal interaction ─────────────────────────────────────────────────────


def stdin_is_terminal() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def interactive() -> bool:
    """Whether rvs may prompt: stdin is a terminal and output is not JSON."""
    return stdin_is_terminal() and not output.is_json()


def confirm(question: str, *, yes: bool, what: str = "This change") -> None:
    """Ask y/N in a terminal; without one, ``--yes`` is required (exit 2 otherwise)."""
    if yes:
        return
    if not interactive():
        raise UsageError(f"{what} needs confirmation; pass --yes to confirm without a terminal.")
    if not typer.confirm(output.plain(question), default=False, err=True):
        raise typer.Exit(1)


def confirm_typed_name(name: str, *, action: str, yes: bool) -> None:
    """Ask the person to type *name* before a dangerous change; ``--yes`` skips it.

    Without a terminal, ``--yes`` is required (exit 2 otherwise).
    """
    if yes:
        return
    if not interactive():
        raise UsageError(f"To {action} {name} without a terminal, pass --yes.")
    typed = typer.prompt(f"Type {output.plain(name)} to confirm", default="", err=True)
    if typed.strip() != name:
        output.error("The name did not match; nothing was changed.")
        raise typer.Exit(1)
