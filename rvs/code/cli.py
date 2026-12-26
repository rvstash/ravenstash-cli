"""Typer classes and options shared by every `rvs code` command group.

Create each group with :class:`CodeTyper`. Its groups are
:class:`~rvs.groups.ProductGroup`: called without a command, a group prints its
help and exits 0, and click's usage errors print the ``UsageInvalid`` JSON error
under root ``--json``. Its commands accept a bare ``--json`` (which lists the
fields) and get ``--jq`` (see :mod:`rvs.code.jqfilter`). A command that passes
arguments to git after ``--`` uses ``cls=PassthroughCommand`` and reads them
with :func:`passthrough`.
"""

import sys
from typing import TYPE_CHECKING, Any, NoReturn

import typer
from typer._click.exceptions import NoSuchOption
from typer.core import TyperCommand

from .. import output
from ..groups import CONFIRMATION_REQUIRED, ProductGroup
from ..identity import COMMAND
from . import gh_flags, jqfilter
from .errors import CodeError, UsageError, report


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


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
        if getattr(param, "is_flag", False):
            # A plain on/off flag of the same name, such as `pr create --draft`.
            continue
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


def alternatives(values: Sequence[str]) -> str:
    """``a``, ``a or b``, or ``a, b, or c``; a value with a space is quoted."""
    words = [f'"{value}"' if " " in value else value for value in values]
    if len(words) < 3:
        return " or ".join(words)
    return ", ".join(words[:-1]) + f", or {words[-1]}"


def choice(value: str, option: str, values: Sequence[str]) -> str:
    """*value* when it is one of *values*; otherwise a usage error that names *option*."""
    if value in values:
        return value
    invalid_choice(value, option, values)


def invalid_choice(value: str, option: str, values: Sequence[str]) -> NoReturn:
    raise UsageError(
        f'Invalid value "{value}" for {option}: use {alternatives(values)}.',
        details={"option": option, "values": list(values)},
    )


def refused_flag(option: str, refusal: gh_flags.Refusal) -> UsageError:
    """The usage error (exit 2) for a gh flag that `rvs code` refuses on purpose."""
    name = option.split("=", 1)[0]
    return UsageError(
        f"{name} is not supported: {refusal.reason}.",
        hint=refusal.hint,
        details={"option": name},
    )


def only_one(*options: tuple[str, bool]) -> None:
    """Refuse more than one of the given ``(option, given)`` pairs (exit 2)."""
    given = [name for name, present in options if present]
    if len(given) == 2:
        raise UsageError(f"Pass either {given[0]} or {given[1]}, not both.")
    if len(given) > 2:
        raise UsageError(f"Pass only one of {', '.join(given[:-1])}, and {given[-1]}.")


def _json_fields_option(command: TyperCommand) -> Any:
    """*command*'s ``--json FIELDS`` option, if it has one (not a plain ``--json`` flag)."""
    for param in command.params:
        if "--json" in getattr(param, "opts", ()) and not getattr(param, "is_flag", False):
            return param
    return None


class CodeCommand(TyperCommand):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        json_fields = _json_fields_option(self)
        has_jq = any("--jq" in getattr(param, "opts", ()) for param in self.params)
        if json_fields is not None and not has_jq:
            self.params.insert(self.params.index(json_fields) + 1, jqfilter.option())

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        names = _implicit_values(self)
        if names:
            args = implicit_value_arguments(args, names)
        try:
            return super().parse_args(ctx, args)
        except NoSuchOption as exc:
            refused = gh_flags.refusal(ctx.command_path, exc.option_name)
            if refused is None:
                raise
            report(refused_flag(exc.option_name, refused))

    def invoke(self, ctx: typer.Context) -> Any:
        expression = ctx.meta.get(jqfilter.META_KEY)
        json_fields = _json_fields_option(self)
        if expression is None or json_fields is None:
            return super().invoke(ctx)
        try:
            if ctx.params.get(json_fields.name or "") is None and not output.is_json():
                raise UsageError("Pass --json FIELDS with --jq.")
            program = jqfilter.compile_expression(expression)
        except CodeError as exc:
            report(exc)
        with jqfilter.active(program):
            return super().invoke(ctx)


class PassthroughCommand(CodeCommand):
    """A command whose arguments after the first ``--`` go to git unchanged."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        if "--" in args:
            index = args.index("--")
            ctx.meta[_PASSTHROUGH_KEY] = args[index + 1 :]
            args = args[:index]
        return super().parse_args(ctx, args)


def passthrough(ctx: typer.Context) -> list[str]:
    """Return the arguments given after ``--`` to a :class:`PassthroughCommand`."""
    return list(ctx.meta.get(_PASSTHROUGH_KEY, []))


class CodeTyper(typer.Typer):
    """A Typer app whose commands are :class:`CodeCommand` unless ``cls`` says otherwise."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("cls", ProductGroup)
        kwargs.setdefault("no_args_is_help", True)
        super().__init__(*args, **kwargs)

    def command(self, name: str | None = None, *, cls: Any = None, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().command(name, cls=cls or CodeCommand, **kwargs)


# ── Shared options ───────────────────────────────────────────────────────────

REPO_METAVAR = "NAMESPACE/REPO"
REPO_HELP = (
    "Git repository: NAMESPACE/REPO (internal:NAMESPACE/REPO or global:NAMESPACE/REPO for "
    "one realm), its cr_... reference (or in/cr_..., gn/cr_...), or a clone URL. Default: "
    "the Git repository of the current checkout's remote."
)
ACCOUNT_HELP = (
    "Account whose namespaces NAMESPACE/REPO is looked up in: user:HANDLE, org:HANDLE, "
    f"or a bare handle. Default: the account chosen with `{COMMAND} account switch`, else "
    "every account you belong to."
)


def repo_option() -> Any:
    return typer.Option(None, "--repo", "-R", metavar=REPO_METAVAR, help=REPO_HELP)


def account_option() -> Any:
    return typer.Option(None, "--account", help=ACCOUNT_HELP)


def profile_option() -> Any:
    # No short form: gh uses -p for other options (such as `pr create --project`).
    return typer.Option(None, "--profile", help=f"{COMMAND} profile to use.")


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


def stdout_is_terminal() -> bool:
    return output.console.is_terminal


def can_choose() -> bool:
    """Whether rvs may show a list to choose from: it is drawn on standard output."""
    return interactive() and stdout_is_terminal()


def choose(options: list[str], message: str, *, initial: int = 0) -> int:
    """Ask in the terminal which of *options*; return its position (see :func:`can_choose`).

    An option may hold anybody's text, such as the title of a run. Each is one line of
    plain text, cut to the terminal's width, so none can look like another option or
    push the marker off the screen. Of a list that is taller than the terminal, the
    part around the marker is shown, with its position.
    """
    from rich.text import Text

    from ..interactive import select_index

    lines = [" ".join(output.plain(option).split()) for option in options]

    def render(selected: int) -> Text:
        # The question and the position need a line each, and the cursor one more.
        height = max(output.console.height - 3, 1)
        first = max(min(selected - height // 2, len(lines) - height), 0)
        shown = [
            f"{'>' if index == selected else ' '} {line}"
            for index, line in enumerate(lines[first : first + height], start=first)
        ]
        if len(shown) < len(lines):
            shown.append(f"  ({selected + 1} of {len(lines)})")
        return Text("\n".join(shown), no_wrap=True, overflow="ellipsis")

    output.note(message)
    return select_index(
        item_count=len(lines), initial_index=initial, render=render, unavailable_message=message
    )


def ask(question: str, *, default: str | None = None) -> str:
    """Ask for one line in the terminal; both texts may be anybody's and are shown plain."""
    shown = f"{question} [{default}]" if default else question
    return typer.prompt(
        " ".join(output.plain(shown).split()), default=default, show_default=False, err=True
    )


def should_ask(*, yes: bool, refusal: str) -> bool:
    """Whether to ask for a confirmation: not with ``--yes``, and only in a terminal.

    Without a terminal (or with root ``--json``) and without ``--yes``, the command
    fails with ``ConfirmationRequired`` and exit status 1, as gh does; *refusal*
    is the message, and it names ``--yes``. Every confirmation of `rvs code` goes
    through here, by way of :func:`confirm` or :func:`confirm_typed_name`.
    """
    if yes:
        return False
    if not interactive():
        raise CodeError(refusal, code=CONFIRMATION_REQUIRED)
    return True


def confirm(question: str, *, yes: bool, what: str = "This change") -> None:
    """Ask y/N in a terminal; without one, ``--yes`` is required (see :func:`should_ask`)."""
    refusal = f"{what} needs confirmation; pass --yes to confirm without a terminal."
    if not should_ask(yes=yes, refusal=refusal):
        return
    if not typer.confirm(output.plain(question), default=False, err=True):
        raise typer.Exit(1)


def confirm_typed_name(name: str, *, action: str, yes: bool) -> None:
    """Ask the person to type *name* before a dangerous change; ``--yes`` skips it.

    Without a terminal, ``--yes`` is required (see :func:`should_ask`).
    """
    if not should_ask(yes=yes, refusal=f"To {action} {name} without a terminal, pass --yes."):
        return
    typed = typer.prompt(f"Type {output.plain(name)} to confirm", default="", err=True)
    if typed.strip() != name:
        output.error("The name did not match; nothing was changed.")
        raise typer.Exit(1)
