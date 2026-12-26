"""The refusals of CI, in the error envelope and exit statuses of `rvs code`.

``Error: <message>`` and a hint on stderr, or with root ``--json`` one
``{"level": "error", "message", "code", ...}`` object; exit status 1 for
failures and 2 for usage errors (:mod:`rvs.code.errors`). CI's codes pass
through unchanged; :data:`_HINTS` says what to do about those whose message
does not. ``InvalidWorkflow`` and ``InvalidInputs`` list what is wrong, and a
change that only the browser can make names the page (``settings_url``). A code
with several causes gets its words from the ``reason`` or the ``limit``.
"""

import functools
from typing import TYPE_CHECKING, Any

from ..client import ApiError
from ..code import errors as code_errors
from ..code.browse import is_web_address
from ..code.errors import NOT_FOUND, PERMISSION_DENIED, CodeError, UsageError, report
from ..identity import COMMAND


if TYPE_CHECKING:
    from collections.abc import Callable


BROWSER_REQUIRED = "BrowserRequired"
VARIABLE_EXISTS = "VariableExists"
WORKFLOW_DISABLED = "WorkflowDisabled"
CI_DISABLED = "CiDisabled"
LOG_EXPIRED = "LogExpired"
ENVIRONMENT_HAS_RULES = "environment_has_rules"
# The services of the API and of CI, each with its own code when it does not answer.
_UNAVAILABLE = (
    "CiUnavailable",
    "CodeUnavailable",
    "CompilerUnavailable",
    "PlatformUnavailable",
    "RequestTimeout",
    "SecretsUnavailable",
    "ServiceBusy",
    "ServiceUnavailable",
    "StorageUnavailable",
)

BETA_HINT = (
    "CI is in private beta: an account without access, or a token that may not read CI, "
    "gets the same answer."
)
NOT_FOUND_HINT = f"Check the value and that you can read it. {BETA_HINT}"
_HINTS = {
    **dict.fromkeys(_UNAVAILABLE, "Try again in a few minutes."),
    NOT_FOUND: NOT_FOUND_HINT,
    "DeveloperSessionRequired": (
        f"Sign in with `{COMMAND} auth login`: an access token or a CI job cannot do this."
    ),
    # Also for a private Git repository that runs nothing for forks.
    CI_DISABLED: f"`{COMMAND} ci status` shows the settings; `{COMMAND} ci enable` changes them.",
    WORKFLOW_DISABLED: f"Turn the workflow on with `{COMMAND} ci workflow enable`.",
    "RunNotCompleted": (
        f"Wait for the run with `{COMMAND} ci run watch`, or stop it with `{COMMAND} ci run cancel`."
    ),
    "RerunExpired": f"Start a new run instead: push a commit, or use `{COMMAND} ci workflow run`.",
    "LogNotReady": f"Follow the log with `{COMMAND} ci run watch`.",
    "DispatchNotDefined": (
        "Add `workflow_dispatch:` under `on:` in the workflow file, or name the branch that "
        "has it with --ref."
    ),
    "InvalidWorkflow": f"Check the file before you push it with `{COMMAND} ci check`.",
    "CiTicketInvalid": "Run the command again.",
    "IdempotencyConflict": "Run the command again.",
    "SecretExists": "A name linked to a secret of a project takes no value; its links are in the web app.",
}
# By ``reason``: a message instead of the server's general one, and a hint.
_REASONS: dict[str, tuple[str | None, str | None]] = {
    "archived": (
        "The Git repository is archived, so its CI cannot change.",
        f"Unarchive it with `{COMMAND} code repo unarchive`.",
    ),
    "browser_required": ("Only a signed-in person in the browser can do this.", None),
    "created_invalid": (
        "The date is not valid.",
        "Use a day such as 2026-12-24, >=2026-12-01, or 2026-12-01..2026-12-24.",
    ),
    "nothing_to_repeat": (None, "To repeat the whole run, leave out --failed and --job."),
    "organization_only": (
        "Only an organization has secrets and variables for several Git repositories.",
        None,
    ),
    "role": (None, "Your role, or the access of this token, does not allow it."),
    "token_permission": (None, "Use a token whose access includes it, or sign in yourself."),
    "too_large": ("The inputs together are too large.", None),
    "unknown_repository": ("Not every Git repository belongs to this account.", None),
    "visibility_not_selected": (
        "Only a secret or variable with --visibility selected has a list of Git repositories.",
        None,
    ),
    "waits_for_maintainer": (
        "The workflow is new, and here a Maintainer turns each new workflow on.",
        f"Turn it on with `{COMMAND} ci workflow enable`.",
    ),
}
# By ``limit``: what cannot grow any more; the number follows.
_LIMITS = {
    "secret_bytes": "The value is larger than CI takes, in bytes",
    "secrets_per_level": "There are as many secrets as CI keeps in one place",
    "variable_bytes": "The value is larger than CI takes, in bytes",
    "variables_per_level": "There are as many variables as CI keeps in one place",
}
_INPUT_REASONS = {
    "boolean": "must be true or false",
    "choice": "must be one of the options that the workflow file lists",
    "number": "must be a number",
    "required": "needs a value",
    "unknown": "is not an input of the workflow",
}


def problem_line(problem: dict[str, Any], *, path: str | None = None) -> str:
    """``path:line:column: message (code). help`` of a workflow file's error or note."""
    where = [str(problem.get("path") or path or "")]
    if problem.get("line"):
        where.append(str(problem["line"]))
        if problem.get("column"):
            where.append(str(problem["column"]))
    place = ":".join(part for part in where if part)
    code = f" ({problem['code']})" if problem.get("code") else ""
    text = f"{problem.get('message') or 'not valid'}{code}"
    if problem.get("help"):
        text = f"{text.rstrip('.')}. {problem['help']}"
    return f"{place}: {text}" if place else text


def browser_required(what: str, url: object) -> CodeError:
    """Only a person in the browser can do *what*; *url* is the page, when the server sent one."""
    page = url if is_web_address(url) else None
    return CodeError(
        f"{what} can only be changed in the browser, by an Admin of the Git repository.",
        code=BROWSER_REQUIRED,
        hint=f"Open {page}" if page else "Open the environment in the CI settings of the web app.",
        details={"reason": ENVIRONMENT_HAS_RULES, **({"settings_url": page} if page else {})},
    )


def _items(details: dict[str, Any], key: str) -> list[dict[str, Any]]:
    found = details.get(key)
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def from_api_error(exc: ApiError) -> CodeError:
    """An API refusal as `rvs code` reports it, with CI's hints and lists."""
    base = code_errors.from_api_error(exc)
    details = base.details or {}
    if details.get("reason") == ENVIRONMENT_HAS_RULES:
        refused = browser_required(
            "The secrets and variables of an environment with protection rules",
            details.get("settings_url"),
        )
        refused.http_status = base.http_status
        return refused
    lines = base.lines
    message, reason_hint = _REASONS.get(str(details.get("reason")), (None, None))
    message = message or base.message
    if exc.code == "InvalidWorkflow":
        message = exc.server_message or "The workflow file is not valid."
        lines = [problem_line(item) for item in _items(details, "errors")]
    elif exc.code == "InvalidInputs":
        lines = [
            f"{item.get('name')}: {_INPUT_REASONS.get(str(item.get('reason')), 'is not valid')}"
            for item in _items(details, "inputs")
        ]
    elif details.get("reason") == "token_permission" and details.get("permission"):
        message = f"This token does not have the permission {details['permission']}."
    elif limit := _LIMITS.get(str(details.get("limit"))):
        maximum = details.get("maximum")
        message = f"{limit}{f': {maximum:,}' if isinstance(maximum, int) else ''}."
    settings_url = details.get("settings_url")
    hint = base.hint or reason_hint or _HINTS.get(exc.code or base.code)
    if base.code == PERMISSION_DENIED and is_web_address(settings_url):
        hint = f"Open {settings_url}"
    return CodeError(
        message,
        code=base.code,
        hint=hint,
        http_status=base.http_status,
        details=base.details,
        lines=lines,
    )


def translate(exc: BaseException) -> CodeError | None:
    """The :class:`CodeError` for an exception a command may raise, else ``None``."""
    if isinstance(exc, ApiError):
        return from_api_error(exc)
    return code_errors.translate(exc)


def ci_command[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run a command and report its failures; apply it under ``@app.command(...)``."""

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


__all__ = [
    "NOT_FOUND",
    "CodeError",
    "UsageError",
    "browser_required",
    "ci_command",
    "from_api_error",
    "problem_line",
    "report",
    "translate",
]
