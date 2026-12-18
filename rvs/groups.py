"""The command group class of every product, such as ``rvs code``.

A product's groups use :class:`ProductGroup` as their Typer ``cls``:

- Called without a command, a group prints its help and exits 0, as ``gh`` does.
- Under root ``--json``, Click's own usage errors (an unknown option or
  command, a missing argument, an invalid value) print one JSON error on
  stderr and exit 2: ``{"level": "error", "message", "code": "UsageInvalid"}``.
  The message ends with the next step: ``Run `rvs code repo view --help` for
  usage.``. Without ``--json``, Click prints them as usual, also with exit 2.

A product's own usage errors use :data:`USAGE_INVALID` and :data:`EXIT_USAGE`
too. A command that needs a confirmation it cannot ask for, without a terminal
or under root ``--json``, and without ``--yes``, fails with
:data:`CONFIRMATION_REQUIRED` and exit status 1, as ``gh`` does.

This module imports only Typer, so a group can use it without slowing down
``rvs``.
"""

from typing import Any

import typer

# Typer vendors its own click; its exceptions are not click's.
from typer._click.exceptions import NoArgsIsHelpError
from typer._click.exceptions import UsageError as ClickUsageError
from typer.core import TyperGroup


EXIT_USAGE = 2
USAGE_INVALID = "UsageInvalid"
CONFIRMATION_REQUIRED = "ConfirmationRequired"


def help_step(command_path: str) -> str:
    """The next step after a usage error of *command_path*."""
    return f"Run `{command_path} --help` for usage."


def usage_message(exc: ClickUsageError, ctx: typer.Context) -> str:
    """Click's message for *exc*, ending with the next step."""
    message = exc.format_message().strip()
    if message and message[-1] not in ".?!":
        message += "."
    # Click gives its errors the failing command's context; one raised without
    # a context names the group that caught it.
    context = exc.ctx or ctx
    return f"{message} {help_step(context.command_path)}".strip()


def handle_usage_error(exc: ClickUsageError, ctx: typer.Context) -> None:
    """Answer a usage error of Click raised in or below a product group.

    A group called without a command prints its help and exits 0: Typer's rich
    help is already on stdout when the error exists, and plain Click returns
    it as the message. Under root ``--json``, any other usage error prints the
    JSON error and exits 2. Otherwise this returns, and Click prints the error.
    """
    if isinstance(exc, NoArgsIsHelpError):
        if text := exc.format_message():
            typer.echo(text)
        raise typer.Exit(0)
    from . import output

    if output.is_json():
        output.fatal(usage_message(exc, ctx), exit_code=EXIT_USAGE, fields={"code": USAGE_INVALID})


class ProductGroup(TyperGroup):
    """A product's command group; see the module documentation.

    It also covers the plain Typer groups and commands below it: they parse
    their arguments inside this group's :meth:`invoke`.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except ClickUsageError as exc:
            handle_usage_error(exc, ctx)
            raise

    def invoke(self, ctx: typer.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ClickUsageError as exc:
            handle_usage_error(exc, ctx)
            raise
