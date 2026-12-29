"""Error codes, exit statuses, and the error envelope of `rvs code`.

Every failure ends in :func:`report`, which prints ``Error: <message>`` and an
optional hint on stderr, or with root ``--json`` one envelope::

    {"level": "error", "message": ..., "code": ..., "hint": ...,
     "http_status": ..., "details": ...}

``hint`` is present only when there is one, and ``http_status`` and ``details``
only for answers from the server. Exit statuses: 0 success, 1 failure, 2 local
usage error (code ``UsageInvalid``, unless a more precise one such as
``AmbiguousRepository`` applies), 69 credential-store state (raised elsewhere),
and git's own status for commands that run git. Codes are an open set: a server
code that rvs does not know passes through unchanged.
"""

import functools
import json
from typing import TYPE_CHECKING, Any, NoReturn

from .. import output
from ..client import ApiError, ApiRouteRetiredError
from ..config import ConfigError
from ..groups import EXIT_USAGE, USAGE_INVALID
from ..identity import COMMAND
from .error_details import (
    CODE_BETA_ACCESS_REQUIRED,
    REPOSITORY_TARGET_AMBIGUOUS,
    access_link,
    ambiguous_match_urls,
)


if TYPE_CHECKING:
    from collections.abc import Callable


EXIT_FAILURE = 1

NOT_SIGNED_IN = "NotSignedIn"
NOT_FOUND = "NotFound"
PERMISSION_DENIED = "PermissionDenied"
VALIDATION_FAILED = "ValidationFailed"
AMBIGUOUS_REPOSITORY = "AmbiguousRepository"
FEATURE_NOT_ENABLED = "FeatureNotEnabled"
RATE_LIMITED = "RateLimited"
NAME_CONFLICT = "NameConflict"
LIMIT_REACHED = "LimitReached"
OUTCOME_UNKNOWN = "OutcomeUnknown"
CONNECTION_FAILED = "ConnectionFailed"
INVALID_RESPONSE = "InvalidResponse"
GIT_NOT_FOUND = "GitNotFound"
GIT_FAILED = "GitFailed"


class CodeError(Exception):
    """A failure with its stable code, an optional hint, and the exit status."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        hint: str | None = None,
        exit_code: int = EXIT_FAILURE,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        super().__init__(output.plain(message))
        self.message = output.plain(message)
        self.code = code
        self.hint = output.plain(hint) if hint else None
        self.exit_code = exit_code
        self.http_status = http_status
        self.details = details
        # Extra human lines after the message, such as the stable URLs of matches.
        self.lines = [output.plain(line) for line in lines or []]

    def envelope(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"level": "error", "message": self.message, "code": self.code}
        if self.hint:
            fields["hint"] = self.hint
        if self.http_status is not None:
            fields["http_status"] = self.http_status
        if self.details:
            fields["details"] = self.details
        return fields


class UsageError(CodeError):
    """A local usage error: a bad argument, a bare ``--json``, an unknown field. Exit 2."""

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        code: str = USAGE_INVALID,
        details: dict[str, Any] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        super().__init__(
            message, code=code, hint=hint, exit_code=EXIT_USAGE, details=details, lines=lines
        )


def feature_not_enabled(feature: str) -> CodeError:
    return CodeError(
        f"This Ravenstash server does not offer Git hosting {feature.replace('_', ' ')}.",
        code=FEATURE_NOT_ENABLED,
        hint=f"Run `{COMMAND} update` for a newer {COMMAND}, or check the server's Code features.",
        details={"feature": feature},
    )


def _server_text(exc: ApiError) -> str:
    """The server's message with its first validation problems, without an HTTP prefix."""
    message = exc.server_message
    if message is None:
        return str(exc)
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    errors = detail.get("errors")
    if isinstance(errors, list):
        problems = [
            f"{'.'.join(str(part) for part in item.get('location') or [])}: {item.get('message')}"
            for item in errors[:3]
            if isinstance(item, dict) and item.get("message")
        ]
        if problems:
            message = f"{message} ({'; '.join(problems)})"
    return message


def from_api_error(exc: ApiError, *, not_found_hint: str | None = None) -> CodeError:
    """Translate an API refusal into a :class:`CodeError` with the table's code and exit."""
    fields = exc.error_fields()
    status = exc.status_code
    details = fields.get("details")
    details = details if isinstance(details, dict) else None
    server_code = exc.code
    message = _server_text(exc)
    common: dict[str, Any] = {"http_status": status, "details": details}
    if isinstance(exc, ApiRouteRetiredError) or status == 410:
        return CodeError(str(exc), code=server_code or "ApiRouteRetired", **common)
    if status == 401 or server_code == "Unauthorized":
        return CodeError(
            "Not signed in, or the sign-in expired.",
            code=NOT_SIGNED_IN,
            hint=f"Run `{COMMAND} auth login`.",
            **common,
        )
    if server_code == CODE_BETA_ACCESS_REQUIRED:
        link = access_link(details)
        return CodeError(
            message,
            code=CODE_BETA_ACCESS_REQUIRED,
            hint=f"Request access: {link}" if link else None,
            **common,
        )
    if server_code == REPOSITORY_TARGET_AMBIGUOUS:
        return CodeError(
            message,
            code=REPOSITORY_TARGET_AMBIGUOUS,
            hint=(
                "Pass one of these stable addresses (or its in/cr_... or gn/cr_... form) "
                f"with -R, pass --account, or run `{COMMAND} account switch`."
            ),
            lines=ambiguous_match_urls(details),
            **common,
        )
    if status == 404 or server_code == NOT_FOUND:
        return CodeError(message, code=server_code or NOT_FOUND, hint=not_found_hint, **common)
    if status == 403 and server_code in {None, "Forbidden", PERMISSION_DENIED}:
        return CodeError(message, code=PERMISSION_DENIED, **common)
    if status == 429 or server_code == RATE_LIMITED:
        retry = f" Try again in {exc.retry_after:g} seconds." if exc.retry_after else ""
        return CodeError(
            f"{message}.{retry}".replace("..", "."), code=server_code or RATE_LIMITED, **common
        )
    if status == 422 and server_code in {None, VALIDATION_FAILED}:
        return CodeError(message, code=VALIDATION_FAILED, **common)
    if server_code == OUTCOME_UNKNOWN:
        return CodeError(
            "Ravenstash got no confirmation of the change: it may have been made.",
            code=OUTCOME_UNKNOWN,
            hint="Look whether it was made before you run the command again.",
            **common,
        )
    return CodeError(message, code=server_code or f"HTTP{status}", **common)


def report(exc: CodeError) -> NoReturn:
    """Print *exc* as the error envelope (JSON) or as ``Error:`` lines, and exit."""
    if output.is_json():
        output.err_console.print(
            json.dumps(exc.envelope(), default=str),
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        raise SystemExit(exc.exit_code)
    output.error(exc.message)
    for line in exc.lines:
        output.err_console.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)
    if exc.hint:
        output.err_console.print(exc.hint, markup=False, highlight=False, soft_wrap=True)
    raise SystemExit(exc.exit_code)


def translate(exc: BaseException) -> CodeError | None:
    """Return the :class:`CodeError` for an exception a command may raise, else ``None``."""
    import httpx2 as httpx

    if isinstance(exc, CodeError):
        return exc
    if isinstance(exc, ApiError):
        return from_api_error(exc)
    if isinstance(exc, httpx.TransportError):
        return CodeError(
            f"Could not reach Ravenstash: {exc}",
            code=CONNECTION_FAILED,
            hint="Check the network connection and try again.",
        )
    if isinstance(exc, UnicodeEncodeError) and "\udc80" <= exc.object[exc.start] <= "\udcff":
        # Python keeps the bytes of an argument that are no text as these characters.
        return UsageError("An argument is not valid UTF-8 text.")
    if isinstance(exc, (KeyError, TypeError, ValueError)) and not isinstance(exc, ConfigError):
        return CodeError(f"Ravenstash returned an unexpected answer: {exc}", code=INVALID_RESPONSE)
    return None


def code_command[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run a command and report its failures through :func:`report`.

    Apply it under ``@app.command(...)``. Typer still sees the command's own
    signature. ``typer.Exit``, ``typer.Abort``, ``SystemExit``, and credential-store
    errors pass through unchanged.
    """

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return function(*args, **kwargs)
        except Exception as exc:
            translated = translate(exc)
            if translated is None:
                raise
            report(translated)

    return wrapper
