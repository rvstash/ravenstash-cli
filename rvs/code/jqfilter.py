"""``--jq EXPRESSION``: filter a command's JSON output with jq, as gh does.

Every command with ``--json FIELDS`` also gets ``--jq`` (``-q``) from
:class:`~rvs.code.cli.CodeCommand`; ``--jq`` needs ``--json FIELDS`` or root
``--json``. The expression is compiled before the command runs (a syntax error
exits 2) and applied by :func:`rvs.code.fields.print_json` to what the command
would have printed. Each result prints on its own line as gh prints it: a
string as raw text, ``null`` as an empty line, a number or boolean as its JSON
text, and an array or object as JSON (indented in a terminal, compact
otherwise), with control characters as escapes. A terminal gets those of a
string other than tab and newline replaced. jq comes from the ``jq`` package,
which bundles libjq.
"""

import json
import math
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from typer.core import TyperOption

from .. import output
from ..safe_text import plain_json
from ..secrets.writers import write_stdout
from .errors import CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Iterator

    import typer


JQ_FAILED = "JqFailed"
META_KEY = "rvs_code_jq"

_ACTIVE: ContextVar[Any | None] = ContextVar("rvs_code_jq_program", default=None)


def _remember(ctx: typer.Context, _param: Any, value: str | None) -> None:
    if value is not None:
        ctx.meta[META_KEY] = value


def option() -> TyperOption:
    """The ``--jq``/``-q`` option; its value goes to ``ctx.meta``, not to the command."""
    return TyperOption(
        param_decls=["--jq", "-q"],
        metavar="EXPRESSION",
        expose_value=False,
        callback=_remember,
        help="Filter JSON output using a jq expression.",
    )


def compile_expression(expression: str) -> Any:
    """Compile *expression*; an empty or invalid one is a usage error (exit 2)."""
    if not expression.strip():
        raise UsageError("Pass a jq expression to --jq, such as --jq '.[].name'.")
    import jq

    try:
        return jq.compile(expression)
    except ValueError as exc:
        lines = [line for line in str(exc).splitlines() if not _summary_line(line)]
        first = _without_prefix(lines[0]) if lines else str(exc)
        raise UsageError(f"Invalid --jq expression: {first}", lines=lines[1:]) from None


def _summary_line(line: str) -> bool:
    return line.startswith("jq: ") and line.rstrip().endswith(("compile error", "compile errors"))


def _without_prefix(line: str) -> str:
    for prefix in ("jq: error: ", "jq: error (at <unknown>): ", "jq: "):
        if line.startswith(prefix):
            return line[len(prefix) :]
    return line


@contextmanager
def active(program: Any) -> Iterator[None]:
    """Apply *program* to :func:`emit` while the command runs."""
    token = _ACTIVE.set(program)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def results(program: Any, data: Any) -> list[Any]:
    """The values *program* outputs for *data*; a jq error is ``JqFailed`` (exit 1)."""
    text = json.dumps(data, default=str, ensure_ascii=False)
    try:
        return list(program.input_text(text).all())
    except ValueError as exc:
        message = _without_prefix(str(exc).strip()) or "the expression failed"
        raise CodeError(f"jq: {message}", code=JQ_FAILED) from None


def format_result(value: Any, *, indent: int | None) -> str:
    """One jq result as gh prints it; see the module documentation."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return str(int(value))
        if math.isfinite(value):
            # Plain decimal notation, never an exponent, as gh prints numbers.
            return format(Decimal(repr(value)), "f")
        return json.dumps(value)
    separators = (",", ":") if indent is None else None
    return plain_json(
        json.dumps(value, ensure_ascii=False, indent=indent, separators=separators, default=str)
    )


def print_results(program: Any, data: Any) -> None:
    """Print each result of *program* for *data* on its own line, tabs and all.

    A terminal gets control characters other than tab and newline replaced. Anything else
    gets every value unchanged, also a job of a CI runner: a script asked for it.
    """
    terminal = bool(getattr(sys.stdout, "isatty", lambda: False)())
    lines = [
        format_result(value, indent=2 if terminal else None) for value in results(program, data)
    ]
    text = "".join(f"{line}\n" for line in lines)
    write_stdout((output.plain(text) if terminal else text).encode("utf-8", "replace"))


def emit(data: Any) -> bool:
    """Print *data* through the active ``--jq`` program; ``False`` when there is none."""
    program = _ACTIVE.get()
    if program is None:
        return False
    print_results(program, data)
    return True
